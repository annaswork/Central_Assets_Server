"""Manager portal central library read-only browsing routes."""

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from motor.motor_asyncio import AsyncIOMotorDatabase

from authorization.manager_session import get_current_manager_session
from config.paths import TEMPLATES_DIR
from controller.asset_controller import list_assets
from controller.base_controller import group_counts_by_ids
from controller.category_controller import in_super_category, list_categories, list_category_options
from controller.manager_controller import get_manager_by_id, verify_manager_central_data_access
from controller.subcategory_controller import get_subcategory, list_subcategories, list_subcategory_options
from controller.super_category_controller import list_super_categories
from database.collections import ASSETS, SUBCATEGORIES
from router.deps import get_db, manager_central_restricted_response
from utils.datetimes import format_datetime_display
from utils.errors import ForbiddenError
from utils.ids import to_object_id

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["format_datetime"] = format_datetime_display

router = APIRouter(tags=["Manager Central Data"])


@router.get("/categories")
async def manager_categories(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=500, alias="page_size"),
    limit: int | None = Query(default=None, ge=1, le=500),
    pageSize: int | None = Query(default=None, ge=1, le=500),
    search: str | None = None,
    sort: str = Query(default="sequence"),
    order: str = Query(default="asc"),
    superCategoryId: str | None = None,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Read-only view of central categories."""
    session = get_current_manager_session(request)
    if not session:
        return RedirectResponse(url="/manager/login", status_code=303)

    try:
        await verify_manager_central_data_access(db, session["user_id"])
    except ForbiddenError as err:
        return manager_central_restricted_response(
            request, templates, session=session, active_tab="categories", detail=err.message
        )

    effective_page_size = pageSize or limit or page_size or 20
    effective_page_size = max(1, min(effective_page_size, 500))

    s_clean = (sort or "sequence").lower()
    o_clean = (order or "asc").lower()
    if s_clean in ("sequence", "order", "custom"):
        sort_by = "sequence"
        sort_order = "asc" if o_clean != "desc" else "desc"
        current_sort = "sequence"
    elif s_clean == "oldest" or (s_clean in ("created_at", "created") and o_clean == "asc"):
        sort_by = "created_at"
        sort_order = "asc"
        current_sort = "oldest"
    elif s_clean in ("newest",) or (s_clean in ("created_at", "created") and o_clean == "desc"):
        sort_by = "created_at"
        sort_order = "desc"
        current_sort = "newest"
    else:
        sort_by = "sequence"
        sort_order = "asc"
        current_sort = "sequence"

    manager, categories_page, super_categories = await asyncio.gather(
        get_manager_by_id(db, session["user_id"]),
        list_categories(
            db,
            page=page,
            page_size=effective_page_size,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order,
            super_category_id=superCategoryId or None,
        ),
        list_super_categories(db),
    )

    items = categories_page.get("items", [])
    cat_ids = [item["id"] for item in items if item.get("id")]
    sub_counts, asset_counts = await asyncio.gather(
        group_counts_by_ids(db, SUBCATEGORIES, "category_id", cat_ids, include_str_forms=False),
        group_counts_by_ids(db, ASSETS, "category_id", cat_ids, include_str_forms=False),
    )
    for item in items:
        cnt = sub_counts.get(str(item["id"]), 0)
        item["subcategory_count"] = cnt
        item["subcategories_count"] = cnt
        item["asset_count"] = asset_counts.get(str(item["id"]), 0)

    return templates.TemplateResponse(
        request=request,
        name="manager/categories/list.html",
        context={
            "session": session,
            "manager": manager,
            "categories": items,
            "data": categories_page,
            "pagination": categories_page,
            "search": search or "",
            "sort": current_sort,
            "order": sort_order,
            "super_categories": super_categories,
            "selected_super": superCategoryId or "",
            "active_tab": "categories",
        },
    )


@router.get("/super-categories")
async def manager_super_categories(
    request: Request,
    search: str | None = None,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Read-only view of central super categories (reuses the Admin list template)."""
    session = get_current_manager_session(request)
    if not session:
        return RedirectResponse(url="/manager/login", status_code=303)

    try:
        await verify_manager_central_data_access(db, session["user_id"])
    except ForbiddenError as err:
        return manager_central_restricted_response(
            request, templates, session=session, active_tab="super_categories", detail=err.message
        )

    return templates.TemplateResponse(
        request=request,
        name="super_categories/list.html",
        context={
            "session": session,
            "manager": await get_manager_by_id(db, session["user_id"]),
            "items": await list_super_categories(db, search=search),
            "search": search or "",
            "read_only": True,
            "active_tab": "super_categories",
        },
    )


@router.get("/subcategories")
async def manager_subcategories(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=500, alias="page_size"),
    limit: int | None = Query(default=None, ge=1, le=500),
    pageSize: int | None = Query(default=None, ge=1, le=500),
    categoryId: str | None = None,
    category_id: str | None = None,
    superCategoryId: str | None = None,
    search: str | None = None,
    sort: str = Query(default="sequence"),
    order: str = Query(default="asc"),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Read-only view of central subcategories."""
    session = get_current_manager_session(request)
    if not session:
        return RedirectResponse(url="/manager/login", status_code=303)

    try:
        await verify_manager_central_data_access(db, session["user_id"])
    except ForbiddenError as err:
        return manager_central_restricted_response(
            request, templates, session=session, active_tab="subcategories", detail=err.message
        )

    effective_page_size = pageSize or limit or page_size or 20
    effective_page_size = max(1, min(effective_page_size, 500))

    effective_cat_id = categoryId or category_id

    s_clean = (sort or "sequence").lower()
    o_clean = (order or "asc").lower()
    if s_clean in ("sequence", "order", "custom"):
        sort_by = "sequence"
        sort_order = "asc" if o_clean != "desc" else "desc"
        current_sort = "sequence"
    elif s_clean == "oldest" or (s_clean in ("created_at", "created") and o_clean == "asc"):
        sort_by = "created_at"
        sort_order = "asc"
        current_sort = "oldest"
    elif s_clean in ("newest",) or (s_clean in ("created_at", "created") and o_clean == "desc"):
        sort_by = "created_at"
        sort_order = "desc"
        current_sort = "newest"
    else:
        sort_by = "sequence"
        sort_order = "asc"
        current_sort = "sequence"

    manager, all_categories, super_categories = await asyncio.gather(
        get_manager_by_id(db, session["user_id"]),
        list_category_options(db),
        list_super_categories(db),
    )
    filter_categories = in_super_category(all_categories, superCategoryId)
    subcategories_page = await list_subcategories(
        db,
        category_id=effective_cat_id,
        page=page,
        page_size=effective_page_size,
        search=search,
        sort_by=sort_by,
        sort_order=sort_order,
        category_ids=[c["id"] for c in filter_categories] if superCategoryId else None,
    )

    cat_map = {str(c["id"]): c.get("name", "") for c in all_categories}
    sub_items = subcategories_page.get("items", [])
    sub_counts = await group_counts_by_ids(
        db,
        ASSETS,
        "sub_category_id",
        [sub["id"] for sub in sub_items if sub.get("id")],
        extra_fields=["subCategoryId", "subcategory_id"],
        deleted_values=[None, False],
    )
    for sub in sub_items:
        cnt = sub_counts.get(str(sub["id"]), 0)
        sub["asset_count"] = cnt
        sub["assets_count"] = cnt
        sub["category_name"] = cat_map.get(str(sub.get("category_id", "")), "Unassigned")

    return templates.TemplateResponse(
        request=request,
        name="manager/subcategories/list.html",
        context={
            "session": session,
            "manager": manager,
            "subcategories": sub_items,
            "categories": filter_categories,
            "super_categories": super_categories,
            "selected_super": superCategoryId or "",
            "categoryId": effective_cat_id or "",
            "category_id": effective_cat_id or "",
            "selected_category_id": effective_cat_id or "",
            "data": subcategories_page,
            "pagination": subcategories_page,
            "search": search or "",
            "sort": current_sort,
            "order": sort_order,
            "active_tab": "subcategories",
        },
    )


@router.get("/assets")
async def manager_assets(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=500, alias="page_size"),
    limit: int | None = Query(default=None, ge=1, le=500),
    pageSize: int | None = Query(default=None, ge=1, le=500),
    categoryId: str | None = None,
    category_id: str | None = None,
    subCategoryId: str | None = None,
    sub_category_id: str | None = None,
    superCategoryId: str | None = None,
    type: str | None = None,
    q: str | None = None,
    search: str | None = None,
    sort: str = Query(default="sequence"),
    order: str = Query(default="asc"),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Read-only view of central assets."""
    session = get_current_manager_session(request)
    if not session:
        return RedirectResponse(url="/manager/login", status_code=303)

    try:
        await verify_manager_central_data_access(db, session["user_id"])
    except ForbiddenError as err:
        return manager_central_restricted_response(
            request, templates, session=session, active_tab="assets", detail=err.message
        )

    effective_page_size = pageSize or limit or page_size or 20
    effective_page_size = max(1, min(effective_page_size, 500))

    manager = await get_manager_by_id(db, session["user_id"])

    effective_cat = categoryId or category_id
    effective_sub = subCategoryId or sub_category_id
    search_query = q or search

    clean_type = (type or "").strip().lower()
    if clean_type in ("image", "images"):
        selected_type = "images"
    elif clean_type in ("video", "videos"):
        selected_type = "videos"
    elif clean_type in ("audio", "audios"):
        selected_type = "audios"
    elif clean_type in ("json", "json_data"):
        selected_type = "json"
    elif clean_type in ("frame", "frames"):
        selected_type = "frames"
    else:
        selected_type = ""

    # If subcategory provided but category missing, resolve category from subcategory
    if effective_sub and not effective_cat:
        try:
            sub_doc = await get_subcategory(db, effective_sub)
            if sub_doc and "category_id" in sub_doc:
                effective_cat = str(sub_doc["category_id"])
        except Exception:
            pass

    # Normalize sort & order
    s_clean = (sort or "sequence").lower()
    o_clean = (order or "asc").lower()
    if s_clean in ("sequence", "order", "custom"):
        effective_sort_by = "sequence"
        effective_sort_order = "asc" if o_clean != "desc" else "desc"
        current_sort = "sequence"
    elif s_clean in ("name", "by_name", "title"):
        effective_sort_by = "name"
        effective_sort_order = "asc" if o_clean != "desc" else "desc"
        current_sort = "name"
    elif s_clean == "oldest" or (s_clean in ("created_at", "created") and o_clean == "asc"):
        effective_sort_by = "created_at"
        effective_sort_order = "asc"
        current_sort = "oldest"
    elif s_clean == "most_viewed" or (s_clean == "views" and o_clean != "asc"):
        effective_sort_by = "views"
        effective_sort_order = "desc"
        current_sort = "most_viewed"
    elif s_clean == "views" and o_clean == "asc":
        effective_sort_by = "views"
        effective_sort_order = "asc"
        current_sort = "views"
    elif s_clean == "most_downloaded" or (s_clean == "downloads" and o_clean != "asc"):
        effective_sort_by = "downloads"
        effective_sort_order = "desc"
        current_sort = "most_downloaded"
    elif s_clean == "downloads" and o_clean == "asc":
        effective_sort_by = "downloads"
        effective_sort_order = "asc"
        current_sort = "downloads"
    elif s_clean in ("newest",) or (s_clean in ("created_at", "created") and o_clean == "desc"):
        effective_sort_by = "created_at"
        effective_sort_order = "desc"
        current_sort = "newest"
    else:
        effective_sort_by = "sequence"
        effective_sort_order = "asc"
        current_sort = "sequence"

    manager, all_categories, super_categories = await asyncio.gather(
        get_manager_by_id(db, session["user_id"]),
        list_category_options(db),
        list_super_categories(db),
    )
    filter_categories = in_super_category(all_categories, superCategoryId)
    super_cat_ids = [c["id"] for c in filter_categories] if superCategoryId else None

    async def _subs_for_map() -> list[dict[str, Any]]:
        if effective_cat:
            return await list_subcategory_options(db)
        return []

    assets_page, all_subs, all_subs_for_map = await asyncio.gather(
        list_assets(
            db,
            category_id=effective_cat,
            sub_category_id=effective_sub,
            search=search_query,
            page=page,
            page_size=effective_page_size,
            sort_by=effective_sort_by,
            sort_order=effective_sort_order,
            asset_type=selected_type,
            category_ids=super_cat_ids,
        ),
        list_subcategory_options(db, category_id=effective_cat, category_ids=super_cat_ids),
        _subs_for_map(),
    )

    category_map = {str(c["id"]): c.get("name", "") for c in all_categories}
    subcategory_map = {
        str(s["id"]): s.get("name", "")
        for s in (all_subs_for_map if effective_cat else all_subs)
    }

    items = assets_page.get("items", [])
    for item in items:
        cat_id_str = str(item.get("category_id", ""))
        sub_id_str = str(item.get("sub_category_id", ""))
        item["category_name"] = category_map.get(cat_id_str, item.get("category_name") or "")
        item["sub_category_name"] = subcategory_map.get(sub_id_str, item.get("sub_category_name") or "")

    return templates.TemplateResponse(
        request=request,
        name="manager/assets/list.html",
        context={
            "session": session,
            "manager": manager,
            "assets": items,
            "data": assets_page,
            "pagination": assets_page,
            "page_size": effective_page_size,
            "categories": filter_categories,
            "super_categories": super_categories,
            "selected_super": superCategoryId or "",
            "subcategories": all_subs,
            "selected_cat": effective_cat or "",
            "category_id": effective_cat or "",
            "categoryId": effective_cat or "",
            "selected_sub": effective_sub or "",
            "sub_category_id": effective_sub or "",
            "subCategoryId": effective_sub or "",
            "selected_type": selected_type,
            "type": selected_type,
            "search": search_query or "",
            "q": search_query or "",
            "sort": effective_sort_by,
            "order": effective_sort_order,
            "current_sort": current_sort,
            "active_tab": "assets",
        },
    )
