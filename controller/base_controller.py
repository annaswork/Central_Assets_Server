from datetime import datetime
from typing import Any

from bson import ObjectId

from utils.datetimes import to_iso_z
from utils.responses import page_response


def _serialize_value(val: Any) -> Any:
    if isinstance(val, ObjectId):
        return str(val)
    if isinstance(val, datetime):
        return to_iso_z(val)
    if isinstance(val, list):
        return [_serialize_value(x) for x in val]
    if isinstance(val, dict):
        return {k: _serialize_value(v) for k, v in val.items()}
    if isinstance(val, str) and ("localhost" in val or "127.0.0.1" in val) and "/static/" in val:
        import re
        return re.sub(r"^https?://(?:localhost|127\.0\.0\.1)(?::\d+)?(?=/static/)", "", val)
    return val


def serialize_mongo_doc(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Format MongoDB document by converting _id to id string and removing internal fields."""
    if not doc:
        return None
    d = dict(doc)
    if "_id" in d:
        d["id"] = str(d["_id"])
        del d["_id"]

    for k, v in list(d.items()):
        d[k] = _serialize_value(v)

    return d


def serialize_mongo_docs(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Format list of MongoDB documents."""
    return [serialize_mongo_doc(doc) for doc in docs if doc is not None]  # type: ignore


def format_page_response(
    items: list[dict[str, Any]], total: int, page: int, page_size: int
) -> dict[str, Any]:
    """Return standard paginated response envelope."""
    serialized = serialize_mongo_docs(items)
    return page_response(items=serialized, total=total, page=page, page_size=page_size)


async def execute_central_bulk_action(
    db: Any,
    collection_name: str,
    ids: list[str],
    action: str,
) -> dict[str, Any]:
    """Execute bulk update actions (enable, disable, set_premium, set_normal) on central collections."""
    from utils.datetimes import utc_now
    from utils.errors import ValidationError
    from utils.ids import to_object_id

    if not ids:
        return {"success": True, "modified_count": 0, "message": "No items selected"}

    update_fields: dict[str, Any] = {"updated_at": utc_now()}
    if action == "enable":
        update_fields["is_enabled"] = True
    elif action == "disable":
        update_fields["is_enabled"] = False
    elif action == "set_premium":
        update_fields["is_premium"] = True
    elif action in ("set_normal", "remove_premium"):
        update_fields["is_premium"] = False
    elif action == "delete":
        update_fields["deleted_at"] = utc_now()
    else:
        raise ValidationError(f"Unsupported bulk action: '{action}'")

    oids = [to_object_id(i) for i in ids if i]
    if not oids:
        return {"success": True, "modified_count": 0, "message": "No valid IDs provided"}

    if action == "delete":
        from database.collections import (
            ASSETS,
            CATEGORIES,
            INSTANCE_ASSETS,
            INSTANCE_CATEGORIES,
            INSTANCE_SUBCATEGORIES,
            SUBCATEGORIES,
        )

        if collection_name == ASSETS:
            from controller.asset_controller import delete_asset_file_from_disk

            cursor = db[collection_name].find({"_id": {"$in": oids}})
            docs = await cursor.to_list(length=len(oids))
            for doc in docs:
                delete_asset_file_from_disk(doc)
            await db[INSTANCE_ASSETS].delete_many({"source_id": {"$in": oids}})

        elif collection_name == SUBCATEGORIES:
            from controller.asset_controller import delete_asset_file_from_disk

            child_assets = (
                await db[ASSETS].find({"sub_category_id": {"$in": oids}}).to_list(length=None)
            )
            child_asset_ids = [c["_id"] for c in child_assets]
            for child in child_assets:
                delete_asset_file_from_disk(child)
            await db[ASSETS].delete_many({"sub_category_id": {"$in": oids}})
            await db[INSTANCE_SUBCATEGORIES].delete_many({"source_id": {"$in": oids}})
            clauses = [{"sub_category_id": {"$in": oids}}]
            if child_asset_ids:
                clauses.append({"source_id": {"$in": child_asset_ids}})
            await db[INSTANCE_ASSETS].delete_many({"$or": clauses} if len(clauses) > 1 else clauses[0])

        elif collection_name == CATEGORIES:
            from controller.asset_controller import delete_asset_file_from_disk

            child_assets = (
                await db[ASSETS].find({"category_id": {"$in": oids}}).to_list(length=None)
            )
            child_asset_ids = [c["_id"] for c in child_assets]
            for child in child_assets:
                delete_asset_file_from_disk(child)

            child_subs = (
                await db[SUBCATEGORIES].find({"category_id": {"$in": oids}}).to_list(length=None)
            )
            child_sub_ids = [s["_id"] for s in child_subs]

            await db[ASSETS].delete_many({"category_id": {"$in": oids}})
            await db[SUBCATEGORIES].delete_many({"category_id": {"$in": oids}})
            await db[INSTANCE_CATEGORIES].delete_many({"source_id": {"$in": oids}})

            sub_clauses = [{"category_id": {"$in": oids}}]
            if child_sub_ids:
                sub_clauses.append({"source_id": {"$in": child_sub_ids}})
            await db[INSTANCE_SUBCATEGORIES].delete_many({"$or": sub_clauses} if len(sub_clauses) > 1 else sub_clauses[0])

            asset_clauses: list[dict[str, Any]] = [{"category_id": {"$in": oids}}]
            if child_sub_ids:
                asset_clauses.append({"sub_category_id": {"$in": child_sub_ids}})
            if child_asset_ids:
                asset_clauses.append({"source_id": {"$in": child_asset_ids}})
            await db[INSTANCE_ASSETS].delete_many({"$or": asset_clauses} if len(asset_clauses) > 1 else asset_clauses[0])

        del_res = await db[collection_name].delete_many({"_id": {"$in": oids}})
        count = del_res.deleted_count
    else:
        upd_res = await db[collection_name].update_many(
            {"_id": {"$in": oids}, "deleted_at": None},
            {"$set": update_fields},
        )
        count = upd_res.modified_count

    from database.materialized import bump_all_instance_catalog_versions

    await bump_all_instance_catalog_versions(db)

    action_labels = {
        "enable": "enabled",
        "disable": "disabled",
        "set_premium": "set to premium",
        "set_normal": "premium removed",
        "remove_premium": "premium removed",
        "delete": "deleted",
    }
    label = action_labels.get(action, "updated")

    return {
        "success": True,
        "modified_count": count,
        "action": action,
        "message": f"Successfully {label} {count} item(s)",
    }


async def group_counts_by_ids(
    db: Any,
    collection_name: str,
    field: str,
    ids: list[Any],
    *,
    extra_fields: list[str] | None = None,
    include_str_forms: bool = True,
    deleted_values: list[Any] | None = None,
) -> dict[str, int]:
    """Count non-deleted documents grouped by `field` for a page of parent IDs in one aggregation."""
    from collections import defaultdict
    from utils.ids import to_object_id

    if not ids:
        return {}

    match_vals: list[Any] = []
    for raw in ids:
        if raw is None:
            continue
        try:
            oid = to_object_id(raw)
            match_vals.append(oid)
            if include_str_forms:
                match_vals.append(str(oid))
        except Exception:
            match_vals.append(str(raw))

    if not match_vals:
        return {}

    del_filter: Any = {"$in": deleted_values} if deleted_values is not None else None
    fields = [field, *(extra_fields or [])]
    match_cond: dict[str, Any] = (
        {field: {"$in": match_vals}}
        if len(fields) == 1
        else {"$or": [{f: {"$in": match_vals}} for f in fields]}
    )
    match_cond["deleted_at"] = del_filter

    group_key: Any = f"${field}"
    if len(fields) > 1:
        expr: Any = f"${fields[-1]}"
        for f in reversed(fields[:-1]):
            expr = {"$ifNull": [f"${f}", expr]}
        group_key = expr

    counts: dict[str, int] = defaultdict(int)
    async for row in db[collection_name].aggregate([{"$match": match_cond}, {"$group": {"_id": group_key, "n": {"$sum": 1}}}]):
        if row.get("_id") is not None:
            counts[str(row["_id"])] += int(row["n"])
    return dict(counts)
