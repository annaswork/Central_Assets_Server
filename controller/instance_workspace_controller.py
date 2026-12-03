"""App instance working-set logic shared by the Admin and Manager portals.

Routers only handle auth/access checks and template/JSON rendering; everything else lives here.
"""

import asyncio
import re
from collections import defaultdict
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError, OperationFailure

from config.constants import MAX_APP_PAGE_SIZE
from controller.app_instance_controller import get_instance_page_size
from controller.asset_controller import asset_has_type, list_assets
from controller.catalog_controller import (
    _asset_match_filter,
    build_materialized_asset_match,
    dead_asset_row_ids,
    get_asset_index,
    get_resolved_assets,
    get_resolved_categories,
    get_resolved_subcategories,
    get_resolved_super_categories,
    materialized_asset_sort_tuples,
)
from controller.category_controller import list_categories
from controller.reference_controller import link_super_category
from controller.subcategory_controller import list_subcategories
from controller.super_category_controller import list_super_categories
from database.collections import (
    APP_INSTANCES,
    ASSETS,
    INSTANCE_ASSETS,
    INSTANCE_CATEGORIES,
    INSTANCE_SUBCATEGORIES,
    INSTANCE_SUPER_CATEGORIES,
    SUBCATEGORIES,
)
from database.materialized import bump_instance_catalog_version, instance_is_materialized
from database.repository import instance_collection
from utils.datetimes import utc_now
from utils.errors import ValidationError
from utils.ids import to_object_id
from utils.sequencing import compute_next_sequence


ASSET_PAGE_SIZES = (20, 40, 60, 100, 200)


def _clean(val: str | None) -> str | None:
    return val.strip() if val and val.strip() else None


async def _group_counts(db: AsyncIOMotorDatabase, coll: str, match: dict[str, Any], field: str) -> dict[str, int]:
    """Count docs per `field` in one aggregation, keyed by str(value) (ObjectId and str forms merge)."""
    counts: dict[str, int] = defaultdict(int)
    async for row in db[coll].aggregate([{"$match": match}, {"$group": {"_id": f"${field}", "n": {"$sum": 1}}}]):
        if row["_id"] is not None:
            counts[str(row["_id"])] += row["n"]
    return counts


def _raw_count(raw: dict[str, int], fid: str, src: str) -> int:
    """Stored count under either id form (instance _id or central source_id)."""
    return raw.get(fid, 0) + (raw.get(src, 0) if src and src != fid else 0)


def _live_count(counts: dict[str, int], raw: dict[str, int], fid: str, src: str) -> int:
    """Resolved count by id/sourceId, else the raw stored count under either id form."""
    n = counts.get(fid, 0) or (counts.get(src, 0) if src else 0)
    return n or _raw_count(raw, fid, src)


def _name_map(docs: list[dict[str, Any]]) -> dict[str, Any]:
    names: dict[str, Any] = {}
    for d in docs:
        if d.get("id"):
            names[str(d["id"])] = d.get("name")
        if d.get("sourceId"):
            names[str(d["sourceId"])] = d.get("name")
    return names


async def build_instance_content(
    db: AsyncIOMotorDatabase,
    instance_id: str,
    *,
    category_id: str | None = None,
    sub_category_id: str | None = None,
    sort: str | None = None,
    asset_type: str | None = None,
    search_query: str = "",
    folder_cat: str | None = None,
    folder_sort: str | None = None,
    folder_search: str | None = None,
    folder_super: str | None = None,
    super_category_id: str | None = None,
    page: int = 1,
    page_size: int | None = None,
    folder_page: int = 1,
    folder_page_size: int | None = None,
    extra_name_categories: list[dict[str, Any]] | None = None,
    extra_name_subcategories: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve folders, live counts, and filtered assets for the instance content page."""
    inst_oid = to_object_id(instance_id)
    live = {"app_instance_id": inst_oid, "deleted_at": None}

    async def _default_ps() -> int:
        if page_size is None or folder_page_size is None:
            return await get_instance_page_size(db, instance_id)
        return ASSET_PAGE_SIZES[0]

    (
        default_ps,
        categories,
        all_subcategories,
        super_categories,
        central_supers,
        linked_super_raw,
        raw_cat_subs,
        mat_ready,
        dead_ids,
    ) = await asyncio.gather(
        _default_ps(),
        get_resolved_categories(db, app_instance_id=instance_id),
        get_resolved_subcategories(db, app_instance_id=instance_id),
        get_resolved_super_categories(db, app_instance_id=instance_id),
        list_super_categories(db),
        db[INSTANCE_SUPER_CATEGORIES].distinct("source_id", live),
        _group_counts(db, INSTANCE_SUBCATEGORIES, live, "category_id"),
        instance_is_materialized(db, inst_oid),
        dead_asset_row_ids(db, inst_oid),
    )

    resolved_page_size = max(1, min(int(page_size if page_size is not None else default_ps), MAX_APP_PAGE_SIZE))
    resolved_folder_page_size = max(
        1, min(int(folder_page_size if folder_page_size is not None else default_ps), MAX_APP_PAGE_SIZE)
    )
    s_order = sort or "sequence"
    clean_type = (asset_type or "").strip().lower()
    needs_payload = bool(clean_type or search_query)
    indexed_page = (not needs_payload and s_order == "sequence") or mat_ready

    cat_sub_counts: dict[str, int] = defaultdict(int)
    for s in all_subcategories:
        if s.get("categoryId"):
            cat_sub_counts[str(s["categoryId"])] += 1

    live_assets: dict[str, Any] = {**live}
    if mat_ready:
        live_assets["central_deleted"] = {"$ne": True}
    if dead_ids:
        live_assets["_id"] = {"$nin": dead_ids}

    raw_cat_assets: dict[str, int] = defaultdict(int)
    raw_sub_assets: dict[str, int] = defaultdict(int)
    group = {"$group": {"_id": {"c": "$category_id", "s": "$sub_category_id"}, "n": {"$sum": 1}}}
    async for row in db[INSTANCE_ASSETS].aggregate([{"$match": live_assets}, group]):
        for counts, key in ((raw_cat_assets, row["_id"].get("c")), (raw_sub_assets, row["_id"].get("s"))):
            if key is not None:
                counts[str(key)] += row["n"]

    for cat in categories:
        cid = str(cat.get("id") or "")
        c_src = str(cat.get("sourceId") or cat.get("source_id") or "")
        cat["subcategories_count"] = _live_count(cat_sub_counts, raw_cat_subs, cid, c_src)
        cat["assets_count"] = _raw_count(raw_cat_assets, cid, c_src)

    for sub in all_subcategories:
        sid = str(sub.get("id") or "")
        s_src = str(sub.get("sourceId") or sub.get("source_id") or "")
        sub["assets_count"] = _raw_count(raw_sub_assets, sid, s_src)

    # Category alias map: both cat["id"] and cat["sourceId"] resolve to cat["id"]
    cat_alias_map: dict[str, str] = {}
    for c in categories:
        cid = str(c.get("id") or "")
        csrc = str(c.get("sourceId") or c.get("source_id") or "")
        if cid:
            cat_alias_map[cid] = cid
        if csrc:
            cat_alias_map[csrc] = cid

    for s in all_subcategories:
        raw_cat_id = str(s.get("categoryId") or "")
        s["canonicalCategoryId"] = cat_alias_map.get(raw_cat_id, raw_cat_id)
        s["categoryId"] = s["canonicalCategoryId"]
        s["category_id"] = s["canonicalCategoryId"]

    # All valid identifier forms for the selected category (id and sourceId)
    valid_cat_ids: set[str] = set()
    selected_cat_val = ""
    if category_id:
        for c in categories:
            if str(c.get("id")) == category_id or str(c.get("sourceId")) == category_id:
                selected_cat_val = str(c.get("id") or category_id)
                if c.get("id"):
                    valid_cat_ids.add(str(c["id"]))
                if c.get("sourceId"):
                    valid_cat_ids.add(str(c["sourceId"]))
                break
        if not valid_cat_ids:
            valid_cat_ids.add(str(category_id))
            selected_cat_val = str(category_id)

    filtered_subcategories = (
        [s for s in all_subcategories if str(s.get("canonicalCategoryId")) in valid_cat_ids or str(s.get("categoryId")) in valid_cat_ids]
        if category_id
        else all_subcategories
    )

    selected_subcat_val = ""
    if sub_category_id:
        for s in all_subcategories:
            if str(s.get("id")) == sub_category_id or str(s.get("sourceId")) == sub_category_id:
                selected_subcat_val = str(s.get("id") or sub_category_id)
                break
        if not selected_subcat_val:
            selected_subcat_val = str(sub_category_id)

    super_cat_ids = {
        str(v) for c in categories if super_category_id and c.get("superCategoryId") == super_category_id
        for v in (c.get("id"), c.get("sourceId")) if v
    }
    page_size = resolved_page_size

    if indexed_page:
        if mat_ready:
            match = await build_materialized_asset_match(
                db,
                inst_oid,
                category_id=category_id,
                sub_category_id=sub_category_id,
                asset_type=clean_type or None,
                dead_ids=dead_ids,
            )
            extra_clauses: list[dict[str, Any]] = []
            if super_category_id:
                keys = [k for v in super_cat_ids for k in (v, to_object_id(v))]
                extra_clauses.append({"category_id": {"$in": keys}})
            if search_query:
                sq_pat = {"$regex": re.escape(search_query), "$options": "i"}
                matching_cat_keys: list[Any] = []
                for c in categories:
                    if search_query.lower() in (c.get("name") or "").lower():
                        for v in (c.get("id"), c.get("sourceId")):
                            if v:
                                matching_cat_keys.extend((str(v), to_object_id(str(v))))
                matching_sub_keys: list[Any] = []
                for s in all_subcategories:
                    if search_query.lower() in (s.get("name") or "").lower():
                        for v in (s.get("id"), s.get("sourceId")):
                            if v:
                                matching_sub_keys.extend((str(v), to_object_id(str(v))))
                search_or: list[dict[str, Any]] = [
                    {"effective_name": sq_pat},
                    {"effective_tags": sq_pat},
                ]
                if matching_cat_keys:
                    search_or.append({"category_id": {"$in": matching_cat_keys}})
                if matching_sub_keys:
                    search_or.append({"sub_category_id": {"$in": matching_sub_keys}})
                extra_clauses.append({"$or": search_or})
            if extra_clauses:
                match = {"$and": [match, *extra_clauses]}

            sort_tuples = materialized_asset_sort_tuples(s_order, None)
            total_assets = await db[INSTANCE_ASSETS].count_documents(match)
            page = max(1, min(page, (total_assets + page_size - 1) // page_size or 1))
            asset_offset = (page - 1) * page_size
            rows = (
                await db[INSTANCE_ASSETS]
                .find(match, {"_id": 1})
                .sort(sort_tuples)
                .skip(asset_offset)
                .limit(page_size)
                .to_list(length=page_size)
            )
            assets = [{"id": str(r["_id"])} for r in rows]
        else:
            match = await _asset_match_filter(db, inst_oid, category_id, sub_category_id)
            if dead_ids:
                match["_id"] = {"$nin": dead_ids}
            if super_category_id:
                # Folder ids may be stored as ObjectId or str
                keys = [k for v in super_cat_ids for k in (v, to_object_id(v))]
                match = {"$and": [match, {"category_id": {"$in": keys}}]}
            total_assets = await db[INSTANCE_ASSETS].count_documents(match)
            page = max(1, min(page, (total_assets + page_size - 1) // page_size or 1))
            asset_offset = (page - 1) * page_size
            def page_rows(hint: str | None = None) -> Any:
                cursor = db[INSTANCE_ASSETS].find(match, {"_id": 1}).sort([("sequence", 1), ("_id", 1)])
                return (cursor.hint(hint) if hint else cursor).skip(asset_offset).limit(page_size).to_list(length=None)

            if category_id or sub_category_id or super_category_id:
                rows = await page_rows()
            else:
                try:
                    # The planner otherwise often picks an in-memory sort here (10x slower on deep pages)
                    rows = await page_rows("idx_instance_asset_live_sequence")
                except OperationFailure:  # index missing (create_indexes failed at startup): slower, still right
                    rows = await page_rows()
            assets = [{"id": str(r["_id"])} for r in rows]
    else:
        list_assets_fn = get_resolved_assets if needs_payload else get_asset_index
        assets = await list_assets_fn(
            db, app_instance_id=instance_id, category_id=category_id, sub_category_id=sub_category_id, sort=s_order
        )
    if clean_type and not (indexed_page and mat_ready):
        assets = [
            a for a in assets
            if asset_has_type(a.get("more_fields") or a.get("moreFields"), clean_type, a.get("thumbnail_url"))
        ]

    if super_category_id and not indexed_page:
        assets = [a for a in assets if str(a.get("categoryId") or "") in super_cat_ids]

    # In-memory name fallback for instant display
    cat_map = _name_map(categories + (extra_name_categories or []))
    sub_map = _name_map(all_subcategories + (extra_name_subcategories or []))

    def fill_names(rows: list[dict[str, Any]]) -> None:
        for a in rows:
            c_id = str(a.get("categoryId") or "")
            s_id = str(a.get("subCategoryId") or "")
            if not a.get("category_name") or a["category_name"] == "—":
                a["category_name"] = cat_map.get(c_id) or a.get("category_name") or "—"
            a["categoryName"] = a["category_name"]
            if not a.get("subcategory_name") or a["subcategory_name"] == "—":
                a["subcategory_name"] = sub_map.get(s_id) or a.get("subcategory_name") or "—"
            a["subCategoryName"] = a["subcategory_name"]

    if search_query and not (indexed_page and mat_ready):
        fill_names(assets)
        sq = search_query.lower()
        assets = [
            a for a in assets
            if sq in (a.get("name") or "").lower()
            or sq in (a.get("category_name") or "").lower()
            or sq in (a.get("subcategory_name") or "").lower()
            or any(sq in str(t).lower() for t in a.get("tags", []))
        ]

    if not indexed_page:
        total_assets = len(assets)
        page = max(1, min(page, (total_assets + page_size - 1) // page_size or 1))
        asset_offset = (page - 1) * page_size
        assets = assets[asset_offset : asset_offset + page_size]
    if not needs_payload or (indexed_page and mat_ready):
        page_ids = [a["id"] for a in assets]
        if page_ids:
            by_id = {
                a["id"]: a
                for a in await get_resolved_assets(db, app_instance_id=instance_id, sort=s_order, asset_ids=page_ids)
            }
            assets = [by_id[i] for i in page_ids if i in by_id]
        else:
            assets = []
    fill_names(assets)

    # Super categories (optional top level) with live category counts and names on each category
    super_names = {sc["id"]: sc["name"] for sc in super_categories}
    linked_central_ids = {str(i) for i in linked_super_raw if i}
    # Central super categories not in this app yet: picking one on a category links it in
    available_super_categories = [
        sc for sc in central_supers if sc["id"] not in linked_central_ids
    ]
    for c in categories:
        c["super_category_name"] = super_names.get(c.get("superCategoryId") or "")
    for sc in super_categories:
        sc["categories_count"] = sum(1 for c in categories if c.get("superCategoryId") == sc["id"])

    # Folder section filtering
    displayed_categories = list(categories)
    if folder_super == "none":
        displayed_categories = [c for c in displayed_categories if not c.get("super_category_name")]
    elif folder_super:
        displayed_categories = [c for c in displayed_categories if c.get("superCategoryId") == folder_super]
    if folder_cat:
        displayed_categories = [
            c for c in displayed_categories
            if str(c.get("id")) == folder_cat or str(c.get("sourceId")) == folder_cat
        ]

    if folder_search and folder_search.strip():
        fs = folder_search.strip().lower()
        displayed_categories = [
            c for c in displayed_categories
            if fs in (c.get("name") or "").lower()
            or any(
                fs in (s.get("name") or "").lower()
                for s in all_subcategories
                if str(s.get("categoryId")) in (str(c.get("id")), str(c.get("sourceId")))
            )
        ]

    folder_sort_keys = {
        "name": (lambda c: (c.get("name") or "").lower(), False),
        "newest": (lambda c: str(c.get("created_at") or ""), True),
        "oldest": (lambda c: str(c.get("created_at") or ""), False),
        "sequence": (lambda c: c.get("sequence", 0), False),
    }
    if folder_sort and folder_sort.strip().lower() in folder_sort_keys:
        key, reverse = folder_sort_keys[folder_sort.strip().lower()]
        displayed_categories.sort(key=key, reverse=reverse)

    # Keep each super category's categories together (at its first member's spot) so the page can show one block
    first_pos: dict[Any, int] = {}
    for i, c in enumerate(displayed_categories):
        first_pos.setdefault(c.get("superCategoryId") or id(c), i)
    displayed_categories.sort(key=lambda c: first_pos[c.get("superCategoryId") or id(c)])

    total_folders = len(displayed_categories)
    f_page = max(1, min(int(folder_page), (total_folders + resolved_folder_page_size - 1) // resolved_folder_page_size or 1))
    folder_offset = (f_page - 1) * resolved_folder_page_size
    paged_categories = displayed_categories[folder_offset : folder_offset + resolved_folder_page_size]

    subs_by_cat_alias: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sub in all_subcategories:
        for k in (sub.get("canonicalCategoryId"), sub.get("categoryId")):
            if k:
                subs_by_cat_alias[str(k)].append(sub)
    subcategories_by_cat: dict[str, list[dict[str, Any]]] = {}
    for cat in paged_categories:
        seen_sub_ids: set[str] = set()
        grouped: list[dict[str, Any]] = []
        for alias in (cat.get("id"), cat.get("sourceId")):
            if not alias:
                continue
            for sub in subs_by_cat_alias.get(str(alias), []):
                sid = str(sub.get("id") or "")
                if sid not in seen_sub_ids:
                    seen_sub_ids.add(sid)
                    grouped.append(sub)
        subcategories_by_cat[str(cat["id"])] = grouped

    return {
        "categories": paged_categories,
        "all_categories": categories,
        "subcategories": filtered_subcategories,
        "all_subcategories": all_subcategories,
        "subcategories_by_cat": subcategories_by_cat,
        "assets": assets,
        "selected_cat": selected_cat_val,
        "selected_subcat": selected_subcat_val,
        "selected_type": clean_type,
        "type": clean_type,
        "current_sort": s_order,
        "sort": s_order,
        "search": search_query,
        "q": search_query,
        "folder_cat": folder_cat or "",
        "folder_sort": folder_sort or "sequence",
        "folder_search": folder_search or "",
        "super_categories": super_categories,
        "available_super_categories": available_super_categories,
        "folder_super": folder_super or "",
        "selected_super": super_category_id or "",
        "asset_pagination": {"total": total_assets, "page": page, "page_size": page_size},
        "asset_offset": asset_offset,
        "folder_pagination": {
            "total": total_folders,
            "page": f_page,
            "page_size": resolved_folder_page_size,
        },
        "folder_offset": folder_offset,
        "page_sizes": ASSET_PAGE_SIZES,
    }


# --- Central content picker -------------------------------------------------


async def _folder_keys(db: AsyncIOMotorDatabase, coll: str, inst_oid: ObjectId, raw_id: str) -> set[Any]:
    """Every stored form (_id/source_id, ObjectId/str) of an instance folder referenced by raw_id."""
    oid = to_object_id(raw_id)
    keys: set[Any] = {oid, str(oid), raw_id}
    doc = await instance_collection(db, coll).find_one({"app_instance_id": inst_oid, "$or": [{"_id": oid}, {"source_id": oid}]})
    if doc:
        keys |= {doc["_id"], str(doc["_id"])}
        if doc.get("source_id"):
            keys |= {doc["source_id"], str(doc["source_id"])}
    return keys


async def picker_categories(db: AsyncIOMotorDatabase, instance_id: str, q: str | None = None) -> list[dict[str, Any]]:
    inst_oid = to_object_id(instance_id)
    active_ids = set(
        await db[INSTANCE_CATEGORIES].distinct("source_id", {"app_instance_id": inst_oid, "deleted_at": None})
    )
    items = (await list_categories(db, search=_clean(q), page=1, page_size=200)).get("items", [])
    oids = [to_object_id(c["id"]) for c in items]
    match = {"category_id": {"$in": oids}, "deleted_at": None}
    sub_counts = await _group_counts(db, SUBCATEGORIES, match, "category_id")
    asset_counts = await _group_counts(db, ASSETS, match, "category_id")
    for cat, c_oid in zip(items, oids):
        cat["subcategory_count"] = sub_counts.get(str(c_oid), 0)
        cat["asset_count"] = asset_counts.get(str(c_oid), 0)
        cat["already_added"] = c_oid in active_ids
    return items


async def picker_subcategories(
    db: AsyncIOMotorDatabase,
    instance_id: str,
    category_id: str | None = None,
    q: str | None = None,
    target_category_id: str | None = None,
) -> list[dict[str, Any]]:
    inst_oid = to_object_id(instance_id)
    active_docs = await db[INSTANCE_SUBCATEGORIES].find(
        {"app_instance_id": inst_oid, "deleted_at": None}, {"source_id": 1, "category_id": 1}
    ).to_list(length=None)
    active_ids = {s["source_id"] for s in active_docs if s.get("source_id")}
    target_keys = (
        await _folder_keys(db, INSTANCE_CATEGORIES, inst_oid, target_category_id) if target_category_id else set()
    )
    target_ids = {s["source_id"] for s in active_docs if s.get("source_id") and s.get("category_id") in target_keys}

    items = (
        await list_subcategories(db, category_id=_clean(category_id), search=_clean(q), page=1, page_size=500)
    ).get("items", [])
    oids = [to_object_id(sub["id"]) for sub in items]
    asset_counts = await _group_counts(
        db, ASSETS, {"sub_category_id": {"$in": oids}, "deleted_at": None}, "sub_category_id"
    )
    for sub, s_oid in zip(items, oids):
        sub["asset_count"] = asset_counts.get(str(s_oid), 0)
        sub["already_added"] = s_oid in active_ids
        sub["already_in_target"] = s_oid in target_ids
    return items


async def picker_assets(
    db: AsyncIOMotorDatabase,
    instance_id: str,
    category_id: str | None = None,
    sub_category_id: str | None = None,
    q: str | None = None,
    target_sub_category_id: str | None = None,
    page: int = 1,
    page_size: int = 100,
    super_category_id: str | None = None,
) -> dict[str, Any]:
    inst_oid = to_object_id(instance_id)
    active_ids = set(
        await db[INSTANCE_ASSETS].distinct("source_id", {"app_instance_id": inst_oid, "deleted_at": None})
    )
    target_ids: set[Any] = set()
    if target_sub_category_id:
        sub_keys = await _folder_keys(db, INSTANCE_SUBCATEGORIES, inst_oid, target_sub_category_id)
        target_ids = set(
            await db[INSTANCE_ASSETS].distinct(
                "source_id",
                {"app_instance_id": inst_oid, "sub_category_id": {"$in": list(sub_keys)}, "deleted_at": None},
            )
        )

    category_ids = None
    if _clean(super_category_id) and not _clean(category_id):
        cats = await list_categories(db, super_category_id=super_category_id, page=1, page_size=500)
        category_ids = [c["id"] for c in cats.get("items", [])]

    result = await list_assets(
        db,
        category_id=_clean(category_id),
        sub_category_id=_clean(sub_category_id),
        search=_clean(q),
        page=page,
        page_size=page_size,
        category_ids=category_ids,
    )
    items = result.get("items", [])
    for a in items:
        a_oid = to_object_id(a["id"])
        a["already_added"] = a_oid in active_ids
        a["already_in_target"] = a_oid in target_ids
    return {"items": items, "total": result.get("total", 0)}


async def picker_super_categories(db: AsyncIOMotorDatabase, instance_id: str) -> list[dict[str, Any]]:
    """Central super categories with category counts, marked if already referenced in this instance."""
    active_ids = set(
        await db[INSTANCE_SUPER_CATEGORIES].distinct(
            "source_id", {"app_instance_id": to_object_id(instance_id), "deleted_at": None}
        )
    )
    items = await list_super_categories(db)
    for sc in items:
        sc["already_added"] = to_object_id(sc["id"]) in active_ids
    return items


async def build_picker_page(
    db: AsyncIOMotorDatabase,
    instance_id: str,
    target_category_id: str | None = None,
    target_sub_category_id: str | None = None,
    target_super_category_id: str | None = None,
) -> dict[str, Any]:
    """Template context for the full central picker page."""
    return {
        "super_categories": await picker_super_categories(db, instance_id),
        "target_super_category_id": target_super_category_id or "",
        "categories": await picker_categories(db, instance_id),
        "subcategories": await picker_subcategories(db, instance_id, target_category_id=target_category_id),
        "initial_assets": (
            await picker_assets(db, instance_id, target_sub_category_id=target_sub_category_id)
        )["items"],
        "target_category_id": target_category_id or "",
        "target_sub_category_id": target_sub_category_id or "",
    }


# --- Request payload parsing & folder creation ------------------------------


def parse_reference_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize an import request body (id lists and/or polymorphic `items`) into add_references kwargs."""
    ids: dict[str, list[str]] = {
        "super_category_ids": list(data.get("super_category_ids") or []),
        "category_ids": list(data.get("category_ids") or []),
        "sub_category_ids": list(data.get("sub_category_ids") or []),
        "asset_ids": list(data.get("asset_ids") or []),
    }
    type_to_key = {
        "super_category": "super_category_ids",
        "supercategory": "super_category_ids",
        "asset": "asset_ids",
        "category": "category_ids",
        "subcategory": "sub_category_ids",
        "sub_category": "sub_category_ids",
    }
    for item in data.get("items", []):
        key = type_to_key.get(item.get("target_type") or item.get("type"))
        t_id = item.get("target_id") or item.get("id")
        if key and t_id:
            ids[key].append(t_id)
    return {
        **{k: list(dict.fromkeys(v)) for k, v in ids.items()},
        "target_category_id": data.get("target_category_id") or None,
        "target_sub_category_id": data.get("target_sub_category_id") or None,
        "target_super_category_id": data.get("target_super_category_id") or None,
    }


def _parse_tags(raw_tags: Any) -> list[str]:
    """Tags from a comma-separated string or a list; anything else clears them."""
    if isinstance(raw_tags, str):
        raw_tags = raw_tags.split(",")
    if not isinstance(raw_tags, list):
        return []
    return list(dict.fromkeys(str(t).strip() for t in raw_tags if str(t).strip()))


def parse_asset_override_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize an asset override body (snake/camel aliases) into update_item_settings_and_overrides kwargs."""
    is_rewarded = payload.get("is_rewarded")
    if is_rewarded is None:
        is_rewarded = payload.get("isRewarded")
    is_priced = payload.get("is_priced")
    if is_priced is None:
        is_priced = payload.get("isPriced")
    rewarded_credits = payload.get("rewarded_credits")
    if rewarded_credits is None:
        for alias in ("rewardedCredits", "credit", "credits"):
            if alias in payload:
                rewarded_credits = payload[alias]
                break

    overrides: dict[str, Any] = {}
    if "name" in payload:
        overrides["name"] = str(payload["name"] or "").strip() or None
    if "description" in payload:
        desc_val = payload["description"]
        overrides["description"] = str(desc_val).strip() if desc_val is not None else None
    thumb_key = "thumbnail_url" if "thumbnail_url" in payload else ("thumbnailUrl" if "thumbnailUrl" in payload else None)
    if thumb_key:
        overrides["thumbnail_url"] = str(payload[thumb_key] or "").strip() or None
    mf_key = "more_fields" if "more_fields" in payload else ("moreFields" if "moreFields" in payload else None)
    if mf_key:
        mf_val = payload[mf_key]
        overrides["more_fields"] = mf_val if isinstance(mf_val, dict) else None
    if "tags" in payload:
        overrides["tags"] = _parse_tags(payload.get("tags"))

    return {
        "is_enabled": payload.get("is_enabled"),
        "sequence": payload.get("sequence"),
        "is_premium": payload.get("is_premium"),
        "is_rewarded": is_rewarded,
        "is_priced": is_priced,
        "rewarded_credits": rewarded_credits,
        "overrides": overrides or None,
    }


FOLDER_TYPES = {"super_category", "category", "subcategory"}


def parse_folder_override_payload(folder_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize a folder override body into update_item_settings_and_overrides kwargs.

    An empty string for name, thumbnail_url, or image_url clears that override back to central defaults.
    """
    if folder_type not in FOLDER_TYPES:
        raise ValidationError(f"Unknown folder type: {folder_type}")
    is_rewarded = payload.get("is_rewarded")
    if is_rewarded is None:
        is_rewarded = payload.get("isRewarded")
    kwargs: dict[str, Any] = {
        "item_type": folder_type,
        "is_enabled": payload.get("is_enabled"),
        "sequence": payload.get("sequence"),
        "is_premium": payload.get("is_premium"),
        "is_rewarded": is_rewarded,
    }
    overrides: dict[str, Any] = {}
    if "name" in payload:
        overrides["name"] = str(payload["name"] or "").strip() or None
    thumb_key = "thumbnail_url" if "thumbnail_url" in payload else ("thumbnailUrl" if "thumbnailUrl" in payload else None)
    if thumb_key:
        overrides["thumbnail_url"] = str(payload[thumb_key] or "").strip() or None
    img_key = "image_url" if "image_url" in payload else ("imageUrl" if "imageUrl" in payload else None)
    if img_key:
        overrides["image_url"] = str(payload[img_key] or "").strip() or None
    if "tags" in payload:
        overrides["tags"] = _parse_tags(payload["tags"])
    if overrides:
        kwargs["overrides"] = overrides
    return kwargs


async def set_instance_tag_list(db: AsyncIOMotorDatabase, app_instance_id: str, raw_tags: Any) -> list[str]:
    """Replace the app's predefined tag list (the bubbles offered when tagging categories/subcategories)."""
    tags = _parse_tags(raw_tags)
    await db[APP_INSTANCES].update_one(
        {"_id": to_object_id(app_instance_id)}, {"$set": {"tag_list": tags, "updated_at": utc_now()}}
    )
    await bump_instance_catalog_version(db, app_instance_id)
    return tags


def parse_bulk_folder_tags_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse and normalize payload for bulk category and subcategory tagging.

    Supports category_ids, subcategory_ids (or sub_category_ids), and a unified items list:
    [{"type": "category"|"subcategory", "id": "..."}].
    """
    category_ids: list[str] = []
    sub_category_ids: list[str] = []

    for cid in payload.get("category_ids") or []:
        s = str(cid).strip()
        if s and s not in category_ids:
            category_ids.append(s)

    for sid in payload.get("subcategory_ids") or payload.get("sub_category_ids") or []:
        s = str(sid).strip()
        if s and s not in sub_category_ids:
            sub_category_ids.append(s)

    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or item.get("folder_type") or "").lower().strip()
        iid = str(item.get("id") or item.get("folder_id") or "").strip()
        if not iid:
            continue
        if itype in ("category", "categories"):
            if iid not in category_ids:
                category_ids.append(iid)
        elif itype in ("subcategory", "subcategories", "sub_category"):
            if iid not in sub_category_ids:
                sub_category_ids.append(iid)

    raw_tags = payload.get("tags")
    mode = str(payload.get("mode") or "add").lower().strip()
    if mode not in ("add", "replace", "remove"):
        mode = "add"

    return {
        "category_ids": category_ids,
        "sub_category_ids": sub_category_ids,
        "tags": _parse_tags(raw_tags),
        "mode": mode,
    }


async def _create_or_restore_folder(
    db: AsyncIOMotorDatabase,
    coll: str,
    scope: dict[str, Any],
    name: str,
    thumbnail_url: str | None,
    duplicate_msg: str,
    extra: dict[str, Any] | None = None,
) -> ObjectId:
    """Insert a custom (source_id=None) folder within `scope`, or revive a soft-deleted one with the same name.

    `extra` fields (e.g. a category's super_category_id) are written on insert and on revive.
    """
    extra = extra or {}
    now = utc_now()
    existing = await instance_collection(db, coll).find_one({**scope, "name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}})
    if existing:
        if existing.get("deleted_at") is None:
            raise ValidationError(duplicate_msg)
        await instance_collection(db, coll).update_one(
            {"_id": existing["_id"]},
            {"$set": {"deleted_at": None, "is_enabled": True, "updated_at": now, **extra}},
        )
        return existing["_id"]

    max_seq_doc = await instance_collection(db, coll).find_one({**scope, "deleted_at": None}, sort=[("sequence", -1)])
    oid = ObjectId()
    await instance_collection(db, coll).insert_one(
        {
            "_id": oid,
            **scope,
            **extra,
            "source_id": None,
            "name": name,
            "thumbnail_url": thumbnail_url,
            "is_enabled": True,
            "sequence": compute_next_sequence(max_seq_doc.get("sequence") if max_seq_doc else None),
            "overrides": {"name": name, "thumbnail_url": thumbnail_url},
            "created_at": now,
            "updated_at": now,
            "deleted_at": None,
        }
    )
    return oid


async def create_instance_folder(db: AsyncIOMotorDatabase, instance_id: str, data: dict[str, Any]) -> dict[str, Any]:
    """Create a custom super category, category or subcategory folder in an app instance.

    Raises ValidationError on bad input.
    """
    folder_type = str(data.get("folder_type", "category")).strip().lower().replace("super_category", "supercategory")
    name = (data.get("name") or "").strip()
    parent_category_id = (data.get("parent_category_id") or "").strip()
    parent_super_category_id = (data.get("parent_super_category_id") or "").strip()
    thumbnail_url = (data.get("thumbnail_url") or "").strip() or None

    if not name:
        raise ValidationError("Folder name is required")

    inst_oid = to_object_id(instance_id)

    if folder_type == "supercategory":
        oid = await _create_or_restore_folder(
            db,
            INSTANCE_SUPER_CATEGORIES,
            {"app_instance_id": inst_oid},
            name,
            thumbnail_url,
            f"Super category '{name}' already exists in this app instance",
        )
    elif folder_type == "category":
        extra = {}
        if parent_super_category_id:
            extra["super_category_id"] = await _instance_super_id(db, inst_oid, parent_super_category_id)
        oid = await _create_or_restore_folder(
            db,
            INSTANCE_CATEGORIES,
            {"app_instance_id": inst_oid},
            name,
            thumbnail_url,
            f"Category folder '{name}' already exists in this app instance",
            extra,
        )
    elif folder_type == "subcategory":
        if not parent_category_id:
            raise ValidationError("Parent category is required for sub-folder")
        p_oid = to_object_id(parent_category_id)
        parent_cat = await db[INSTANCE_CATEGORIES].find_one(
            {"app_instance_id": inst_oid, "$or": [{"_id": p_oid}, {"source_id": p_oid}], "deleted_at": None}
        )
        if not parent_cat:
            raise ValidationError("Parent category not found in this app instance")
        oid = await _create_or_restore_folder(
            db,
            INSTANCE_SUBCATEGORIES,
            {"app_instance_id": inst_oid, "category_id": parent_cat["_id"]},
            name,
            thumbnail_url,
            f"Subcategory folder '{name}' already exists in this category",
        )
    else:
        raise ValidationError(f"Unknown folder type: {folder_type}")

    await bump_instance_catalog_version(db, inst_oid)
    return {"success": True, "folder_type": folder_type, "id": str(oid), "name": name}


async def _instance_super_id(db: AsyncIOMotorDatabase, inst_oid: ObjectId, raw_id: str) -> ObjectId:
    """Resolve an instance super category by instance _id or source_id.

    A central super category id that isn't in this app yet is linked in (or revived) first.
    """
    try:
        oid = to_object_id(raw_id)
    except ValueError as err:
        raise ValidationError("Invalid super category id") from err
    sup = await instance_collection(db, INSTANCE_SUPER_CATEGORIES).find_one(
        {"app_instance_id": inst_oid, "$or": [{"_id": oid}, {"source_id": oid}], "deleted_at": None}, {"_id": 1}
    )
    if sup:
        return sup["_id"]
    linked = await link_super_category(db, str(inst_oid), str(oid))
    if not linked:
        raise ValidationError("Super category not found")
    return linked


async def set_category_super_category(
    db: AsyncIOMotorDatabase, instance_id: str, category_id: str, super_category_id: str | None
) -> dict[str, Any]:
    """Move an instance category into a super category, or ungroup it when super_category_id is empty."""
    inst_oid = to_object_id(instance_id)
    try:
        c_oid = to_object_id(category_id)
    except ValueError as err:
        raise ValidationError("Invalid category id") from err
    sup_id = await _instance_super_id(db, inst_oid, super_category_id) if super_category_id else None
    try:
        res = await instance_collection(db, INSTANCE_CATEGORIES).update_one(
            {"app_instance_id": inst_oid, "$or": [{"_id": c_oid}, {"source_id": c_oid}], "deleted_at": None},
            {"$set": {"super_category_id": sup_id, "updated_at": utc_now()}},
        )
    except DuplicateKeyError as err:
        raise ValidationError("This category is already in that super category") from err
    if not res.matched_count:
        raise ValidationError("Category not found in this app instance")
    await bump_instance_catalog_version(db, inst_oid)
    return {"success": True, "category_id": category_id, "super_category_id": str(sup_id) if sup_id else None}


def resolve_content_active_tab(
    query_keys: Any,
    *,
    explicit_tab: str | None = None,
    category_id: str | None = None,
    sub_category_id: str | None = None,
    super_category_id: str | None = None,
    selected_type: str | None = None,
    search_query: str = "",
    folder_cat: str | None = None,
    folder_sort: str | None = None,
    folder_search: str | None = None,
) -> str:
    """Resolve whether the instance content workspace opens on 'folders' or 'assets'."""
    if explicit_tab in ("folders", "assets"):
        return explicit_tab
    if "folder_page" in query_keys or "folder_page_size" in query_keys:
        return "folders"
    if (
        category_id
        or sub_category_id
        or super_category_id
        or selected_type
        or search_query
        or "page" in query_keys
        or "page_size" in query_keys
    ):
        return "assets"
    if folder_cat or folder_search or (folder_sort and folder_sort not in ("sequence", "")):
        return "folders"
    return "folders"
