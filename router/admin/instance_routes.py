import asyncio

from fastapi import APIRouter, Depends, Form, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import ValidationError as PydanticValidationError

from authorization.admin_session import get_current_admin_session
from config.constants import MAX_APP_PAGE_SIZE
from config.paths import TEMPLATES_DIR
from controller.app_instance_controller import (
    create_app_instance,
    delete_app_instance,
    get_app_instance,
    list_app_instances,
    update_app_instance,
    update_instance_page_size,
)
from controller.base_controller import serialize_mongo_doc
from controller.catalog_controller import get_resolved_single_asset
from controller.instance_workspace_controller import (
    build_instance_content,
    build_picker_page,
    create_instance_folder,
    parse_asset_override_payload,
    parse_bulk_folder_tags_payload,
    parse_folder_override_payload,
    parse_reference_payload,
    picker_assets,
    picker_categories,
    picker_subcategories,
    resolve_content_active_tab,
    set_category_super_category,
    set_instance_tag_list,
)
from controller.manager_upload_controller import (
    apply_frame_editor_save,
    find_frame_block_key,
    normalize_asset_aliases,
    save_app_level_asset_edit_and_notify,
)
from controller.override_controller import (
    bulk_distribute_subcategory_assets,
    bulk_update_folder_tags,
    distribute_item_tiers,
    reorder_items,
    reset_overrides,
    update_item_settings_and_overrides,
)
from controller.reference_controller import (
    add_references,
    bulk_remove_references,
    get_unresolved_references,
    remove_reference,
)
from database.collections import (
    INSTANCE_ASSETS,
    INSTANCE_CATEGORIES,
    INSTANCE_SUBCATEGORIES,
)
from database.models.app_instance import AppInstanceCreate, AppInstanceUpdate
from database.models.instance_content import (
    BulkDetachPayload,
    BulkDistributeSubcategoryAssetsPayload,
    DistributeTiersPayload,
)
from router.deps import extract_instance_page_size_setting, get_db
from utils.errors import ValidationError
from utils.ids import to_object_id

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
router = APIRouter(prefix="/instances", tags=["Admin App Instances"])


@router.get("")
async def admin_list_instances(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=MAX_APP_PAGE_SIZE),
    search: str | None = None,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    data = await list_app_instances(db, page=page, page_size=page_size, search=search)
    return templates.TemplateResponse(
        request=request,
        name="instances/list.html",
        context={
            "session": session,
            "data": data,
            "search": search or "",
            "active_tab": "instances",
        },
    )


@router.get("/new")
async def admin_new_instance_page(request: Request) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    return templates.TemplateResponse(
        request=request,
        name="instances/form.html",
        context={
            "session": session,
            "instance": None,
            "error": None,
            "active_tab": "instances",
        },
    )


@router.post("/new")
async def admin_create_instance(
    request: Request,
    name: str = Form(...),
    package_name: str | None = Form(default=None),
    page_size: str | None = Form(default=None),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    clean_pkg = (
        package_name.strip()
        if (package_name and package_name.strip() and package_name.strip().lower() != "none")
        else None
    )
    try:
        created = await create_app_instance(
            db,
            AppInstanceCreate(
                name=name.strip(),
                package_name=clean_pkg,
                page_size=page_size,
            ),
        )
        return RedirectResponse(url="/admin/instances", status_code=303)
    except Exception as err:
        return templates.TemplateResponse(
            request=request,
            name="instances/form.html",
            context={
                "session": session,
                "instance": {"name": name, "package_name": package_name, "page_size": page_size},
                "error": str(err),
                "active_tab": "instances",
            },
            status_code=400,
        )


@router.get("/{id}/edit")
async def admin_edit_instance_view(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    instance = await get_app_instance(db, instance_id=id)
    return templates.TemplateResponse(
        request=request,
        name="instances/form.html",
        context={
            "session": session,
            "instance": instance,
            "error": None,
            "active_tab": "instances",
        },
    )


@router.post("/{id}/edit")
async def admin_update_instance(
    request: Request,
    id: str,
    name: str = Form(...),
    package_name: str | None = Form(default=None),
    page_size: str | None = Form(default=None),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    clean_pkg = (
        package_name.strip()
        if (package_name and package_name.strip() and package_name.strip().lower() != "none")
        else None
    )
    clean_ps = page_size.strip() if (page_size is not None and page_size.strip()) else None
    try:
        await update_app_instance(
            db,
            instance_id=id,
            data=AppInstanceUpdate(
                name=name.strip(),
                package_name=clean_pkg,
                page_size=clean_ps,
            ),
        )
        return RedirectResponse(url="/admin/instances", status_code=303)
    except Exception as err:
        return templates.TemplateResponse(
            request=request,
            name="instances/form.html",
            context={
                "session": session,
                "instance": {
                    "id": id,
                    "name": name,
                    "package_name": package_name,
                    "page_size": page_size,
                },
                "error": str(err),
                "active_tab": "instances",
            },
            status_code=400,
        )


@router.patch("/{id}/settings")
@router.post("/{id}/settings")
async def admin_update_instance_settings(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Update per-app instance settings such as default page_size."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})
    raw_page_size = await extract_instance_page_size_setting(request)
    updated = await update_instance_page_size(db, id, raw_page_size)
    return JSONResponse(
        status_code=200,
        content={"success": True, "id": updated["id"], "page_size": updated["page_size"]},
    )


@router.get("/{id}/content")
async def admin_instance_content_view(
    request: Request,
    id: str,
    categoryId: str | None = None,
    subCategoryId: str | None = None,
    tab: str | None = None,
    sort: str | None = None,
    type: str | None = None,
    q: str | None = None,
    search: str | None = None,
    folder_cat: str | None = None,
    folder_sort: str | None = None,
    folder_search: str | None = None,
    folder_super: str | None = None,
    superCategoryId: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=MAX_APP_PAGE_SIZE),
    folder_page: int = Query(default=1, ge=1),
    folder_page_size: int | None = Query(default=None, ge=1, le=MAX_APP_PAGE_SIZE),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    search_query = (q or search or "").strip()
    instance, ctx, unresolved = await asyncio.gather(
        get_app_instance(db, instance_id=id),
        build_instance_content(
            db,
            id,
            category_id=categoryId,
            sub_category_id=subCategoryId,
            sort=sort,
            asset_type=type,
            search_query=search_query,
            folder_cat=folder_cat,
            folder_sort=folder_sort,
            folder_search=folder_search,
            folder_super=folder_super,
            super_category_id=superCategoryId,
            page=page,
            page_size=page_size,
            folder_page=folder_page,
            folder_page_size=folder_page_size,
        ),
        get_unresolved_references(db, app_instance_id=id),
    )

    explicit_tab = tab or request.query_params.get("active_section")
    active_tab_selection = resolve_content_active_tab(
        request.query_params,
        explicit_tab=explicit_tab,
        category_id=categoryId,
        sub_category_id=subCategoryId,
        super_category_id=superCategoryId,
        selected_type=ctx["selected_type"],
        search_query=search_query,
        folder_cat=folder_cat,
        folder_sort=folder_sort,
        folder_search=folder_search,
    )

    return templates.TemplateResponse(
        request=request,
        name="instances/content.html",
        context={
            **ctx,
            "session": session,
            "instance": instance,
            "selected_tab": active_tab_selection,
            "unresolved_count": unresolved["total_unresolved"],
            "active_tab": "instances",
        },
    )


@router.get("/{id}/picker")
async def admin_instance_picker(
    request: Request,
    id: str,
    target_category_id: str | None = None,
    target_sub_category_id: str | None = None,
    target_super_category_id: str | None = None,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    instance = await get_app_instance(db, instance_id=id)
    ctx = await build_picker_page(db, id, target_category_id, target_sub_category_id, target_super_category_id)
    return templates.TemplateResponse(
        request=request,
        name="instances/picker.html",
        context={**ctx, "session": session, "instance": instance, "active_tab": "instances"},
    )


@router.get("/{id}/picker/categories")
async def admin_instance_picker_categories(
    request: Request,
    id: str,
    q: str | None = None,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    items = await picker_categories(db, id, q)
    return JSONResponse(status_code=200, content={"success": True, "items": items})


@router.get("/{id}/picker/subcategories")
async def admin_instance_picker_subcategories(
    request: Request,
    id: str,
    categoryId: str | None = None,
    q: str | None = None,
    target_category_id: str | None = None,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    items = await picker_subcategories(db, id, categoryId, q, target_category_id)
    return JSONResponse(status_code=200, content={"success": True, "items": items})


@router.get("/{id}/picker/assets")
async def admin_instance_picker_assets(
    request: Request,
    id: str,
    categoryId: str | None = None,
    subCategoryId: str | None = None,
    superCategoryId: str | None = None,
    q: str | None = None,
    target_category_id: str | None = None,
    target_sub_category_id: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    res = await picker_assets(db, id, categoryId, subCategoryId, q, target_sub_category_id, page, page_size, superCategoryId)
    return JSONResponse(status_code=200, content={"success": True, **res})


@router.post("/{id}/references")
async def admin_instance_add_references(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        data = await request.json()
    except Exception:
        data = {}

    res = await add_references(db, app_instance_id=id, **parse_reference_payload(data))
    return JSONResponse(status_code=200, content={"success": True, "result": res})


@router.post("/{id}/folders/create")
async def admin_instance_create_folder(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        data = await request.json()
    except Exception:
        data = {}

    try:
        return JSONResponse(status_code=200, content=await create_instance_folder(db, id, data))
    except ValidationError as err:
        return JSONResponse(status_code=400, content={"success": False, "message": err.message})


@router.post("/{id}/categories/{catId}/super")
async def admin_instance_move_category_super(
    request: Request,
    id: str,
    catId: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        res = await set_category_super_category(db, id, catId, data.get("super_category_id") or None)
    except ValidationError as err:
        return JSONResponse(status_code=400, content={"success": False, "message": err.message})
    return JSONResponse(status_code=200, content=res)


@router.delete("/{id}/super-categories/{superId}")
async def admin_instance_delete_super_category_reference(
    request: Request,
    id: str,
    superId: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    res = await remove_reference(db, app_instance_id=id, item_type="super_category", item_id=superId)
    return JSONResponse(status_code=200, content={"success": True, "data": res})


@router.delete("/{id}/categories/{catId}")
async def admin_instance_delete_category_reference(
    request: Request,
    id: str,
    catId: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    res = await remove_reference(db, app_instance_id=id, item_type="category", item_id=catId)
    return JSONResponse(status_code=200, content={"success": True, "data": res})


@router.delete("/{id}/subcategories/{subId}")
async def admin_instance_delete_subcategory_reference(
    request: Request,
    id: str,
    subId: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    res = await remove_reference(db, app_instance_id=id, item_type="subcategory", item_id=subId)
    return JSONResponse(status_code=200, content={"success": True, "data": res})



@router.patch("/{id}/assets/{assetId}/override")
async def admin_instance_asset_override(
    request: Request,
    id: str,
    assetId: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    res = await update_item_settings_and_overrides(
        db, app_instance_id=id, item_type="asset", item_id=assetId, **parse_asset_override_payload(payload)
    )
    return JSONResponse(status_code=200, content={"success": True, "data": serialize_mongo_doc(res)})


@router.patch("/{id}/folders/{folder_type}/{folder_id}/override")
async def admin_instance_folder_override(
    request: Request,
    id: str,
    folder_type: str,
    folder_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Rename, reorder, enable or set premium on a super category / category / subcategory in this instance."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    res = await update_item_settings_and_overrides(
        db, app_instance_id=id, item_id=folder_id, **parse_folder_override_payload(folder_type, payload)
    )
    return JSONResponse(status_code=200, content={"success": True, "data": serialize_mongo_doc(res)})


@router.post("/{id}/folders/{folder_type}/{folder_id}/reset-override")
async def admin_instance_folder_reset_override(
    request: Request,
    id: str,
    folder_type: str,
    folder_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Clear app-level content overrides on a folder so it falls back to Central defaults."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    res = await reset_overrides(
        db,
        app_instance_id=id,
        item_type=folder_type,
        item_id=folder_id,
        fields=["name", "thumbnail_url", "image_url", "tags"],
    )
    return JSONResponse(status_code=200, content={"success": True, "data": serialize_mongo_doc(res)})


@router.get("/{id}/assets/{asset_id}/edit")
async def admin_edit_app_asset_page(
    request: Request,
    id: str,
    asset_id: str,
    return_url: str | None = Query(default=None),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Render App-Level Asset Edit page inside Admin Instance workspace."""
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    from utils.errors import NotFoundError
    from utils.responses import safe_redirect_url

    instance = await get_app_instance(db, id)
    asset = await get_resolved_single_asset(db, app_instance_id=id, asset_id=asset_id)
    if not asset:
        raise NotFoundError("App instance asset not found.")

    normalize_asset_aliases(asset)

    safe_return = safe_redirect_url(return_url, f"/admin/instances/{id}/content?active_section=assets&tab=assets")
    return templates.TemplateResponse(
        request=request,
        name="assets/form_multi.html",
        context={
            "session": session,
            "layout_template": "base.html",
            "portal_mode": "admin_override_edit",
            "form_mode": "app_override_edit",
            "instance": instance,
            "asset": asset,
            "categories": [],
            "subcategories": [],
            "active_tab": "instances",
            "return_url": safe_return,
            "save_action_url": f"/admin/instances/{id}/assets/{asset['id']}/edit",
            "frames_editor_base_url": f"/admin/instances/{id}/assets/{asset['id']}/frames",
            "media_upload_url": "/api/v1/media/upload",
            "media_crop_url": "/api/v1/media/crop",
            "detect_frames_url": "/api/v1/media/detect-frames",
            "check_similarity_url": "/api/v1/media/check-similarity",
            "check_name_url": "",
        },
    )


@router.get("/{id}/assets/{asset_id}/frames")
async def admin_app_asset_frame_editor_page(
    request: Request,
    id: str,
    asset_id: str,
    block_key: str | None = Query(default=None),
    return_url: str | None = Query(default=None),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Render Interactive Frame Placeholder Editor inside Admin App Instance workspace."""
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    from utils.errors import NotFoundError
    from utils.responses import append_query_params, safe_redirect_url

    instance = await get_app_instance(db, id)
    asset = await get_resolved_single_asset(db, app_instance_id=id, asset_id=asset_id)
    if not asset:
        raise NotFoundError("App instance asset not found.")
    normalize_asset_aliases(asset)

    safe_return = safe_redirect_url(return_url, f"/admin/instances/{id}/content?active_section=assets&tab=assets")
    back_url = append_query_params(
        f"/admin/instances/{id}/assets/{asset['id']}/edit",
        {"return_url": safe_return} if safe_return else {},
    )
    frames_block_key = find_frame_block_key(asset.get("more_fields"), block_key)

    return templates.TemplateResponse(
        request=request,
        name="assets/frames_editor.html",
        context={
            "session": session,
            "layout_template": "base.html",
            "portal_mode": "admin_override_edit",
            "instance": instance,
            "asset": asset,
            "active_tab": "instances",
            "return_url": safe_return,
            "back_url": back_url,
            "frames_block_key": frames_block_key,
            "media_upload_url": "/api/v1/media/upload",
            "detect_frames_url": "/api/v1/media/detect-frames",
            "save_frames_url": f"/admin/instances/{id}/assets/{asset['id']}/frames",
        },
    )


@router.post("/{id}/assets/{asset_id}/frames")
async def admin_save_app_asset_frames(
    request: Request,
    id: str,
    asset_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Save Interactive Frame Editor updates at app level for an Admin App Instance."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    res = await apply_frame_editor_save(
        db,
        app_instance_id=id,
        asset_id=asset_id,
        payload=payload,
        manager_user=None,
    )
    return JSONResponse(content=res)


@router.post("/{id}/assets/{asset_id}/edit")
async def admin_save_app_asset_edit(
    request: Request,
    id: str,
    asset_id: str,
    name: str | None = Form(default=None),
    description: str = Form(default=""),
    thumbnail_url: str | None = Form(default=None),
    more_fields_json: str | None = Form(default=None),
    return_url: str | None = Form(default=None),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Save app-level overrides on an asset for this Admin App Instance without mutating Central Data."""
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    import json
    from utils.responses import append_query_params, safe_redirect_url

    more_fields: dict | None = None
    if more_fields_json and more_fields_json.strip():
        try:
            parsed = json.loads(more_fields_json)
            if isinstance(parsed, dict):
                more_fields = parsed
        except Exception:
            pass

    await save_app_level_asset_edit_and_notify(
        db,
        app_instance_id=id,
        asset_id=asset_id,
        payload={
            "name": name,
            "description": description,
            "thumbnail_url": thumbnail_url,
            "more_fields": more_fields,
        },
        manager_user=None,
    )
    target = safe_redirect_url(return_url, f"/admin/instances/{id}/content?active_section=assets&tab=assets")
    return RedirectResponse(url=append_query_params(target, {"msg": "Saved app-level changes."}), status_code=303)


@router.post("/{id}/assets/{asset_id}/reset-override")
async def admin_reset_app_asset_override(
    request: Request,
    id: str,
    asset_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Clear content overrides on an app asset so it falls back to Central Data."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    res = await reset_overrides(
        db,
        app_instance_id=id,
        item_type="asset",
        item_id=asset_id,
        fields=["name", "description", "thumbnail_url", "more_fields"],
    )
    return JSONResponse(status_code=200, content={"success": True, "data": serialize_mongo_doc(res)})


@router.put("/{id}/tags")
async def admin_instance_tag_list(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Replace the app's tag list offered as bubbles when tagging categories/subcategories."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    tags = await set_instance_tag_list(db, id, payload.get("tags"))
    return JSONResponse(status_code=200, content={"success": True, "tags": tags})


@router.post("/{id}/folders/bulk-tags")
async def admin_instance_folders_bulk_tags(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Add, replace, or remove tags on multiple selected categories and subcategories together."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    parsed = parse_bulk_folder_tags_payload(payload)
    if not parsed["category_ids"] and not parsed["sub_category_ids"]:
        return JSONResponse(
            status_code=400,
            content={"success": False, "message": "Please select at least one category or subcategory"},
        )

    if parsed["mode"] == "add" and not parsed["tags"]:
        return JSONResponse(
            status_code=400,
            content={"success": False, "message": "Please enter at least one tag"},
        )

    res = await bulk_update_folder_tags(
        db,
        app_instance_id=id,
        categories=parsed["category_ids"],
        subcategories=parsed["sub_category_ids"],
        tags=parsed["tags"],
        mode=parsed["mode"],
    )
    return JSONResponse(status_code=200, content=res)


@router.post("/{id}/bulk-detach")
async def admin_instance_bulk_detach(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Detach selected categories, subcategories, and/or assets from an app instance."""
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        body = await request.json()
    except Exception:
        body = {}

    try:
        payload = BulkDetachPayload(**body)
    except PydanticValidationError as exc:
        raise ValidationError(str(exc))

    res = await bulk_remove_references(
        db,
        app_instance_id=id,
        category_ids=payload.category_ids,
        subcategory_ids=payload.subcategory_ids,
        asset_ids=payload.asset_ids,
    )
    return JSONResponse(status_code=200, content=res)


@router.delete("/{id}/assets/{assetId}")
async def admin_instance_delete_asset_reference(
    request: Request,
    id: str,
    assetId: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    res = await remove_reference(db, app_instance_id=id, item_type="asset", item_id=assetId)
    return JSONResponse(status_code=200, content={"success": True, "data": res})


@router.post("/{id}/distribute-tiers")
async def admin_instance_distribute_tiers(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        body = await request.json()
    except Exception:
        body = {}

    try:
        payload = DistributeTiersPayload(**body)
    except PydanticValidationError as exc:
        raise ValidationError(str(exc))

    res = await distribute_item_tiers(
        db,
        app_instance_id=id,
        scope_type=payload.scope_type,
        scope_id=payload.scope_id,
        target_type=payload.target_type,
        premium_count=payload.premium_count,
        rewarded_count=payload.rewarded_count,
        normal_frequency=payload.normal_frequency,
        premium_frequency=payload.premium_frequency,
        rewarded_frequency=payload.rewarded_frequency,
        alternate_paid=payload.alternate_paid,
    )
    return JSONResponse(status_code=200, content={"success": True, "data": res})


@router.post("/{id}/bulk-distribute-assets")
async def admin_instance_bulk_distribute_assets(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    try:
        body = await request.json()
    except Exception:
        body = {}

    try:
        payload = BulkDistributeSubcategoryAssetsPayload(**body)
    except PydanticValidationError as exc:
        raise ValidationError(str(exc))

    res = await bulk_distribute_subcategory_assets(
        db,
        app_instance_id=id,
        subcategory_ids=payload.subcategory_ids,
        parent_category_id=payload.parent_category_id,
        apply_to_all=payload.apply_to_all,
        count_mode=payload.count_mode,
        premium_count=payload.premium_count,
        rewarded_count=payload.rewarded_count,
        premium_percent=payload.premium_percent,
        rewarded_percent=payload.rewarded_percent,
        normal_frequency=payload.normal_frequency,
        premium_frequency=payload.premium_frequency,
        rewarded_frequency=payload.rewarded_frequency,
        alternate_paid=payload.alternate_paid,
    )
    return JSONResponse(status_code=200, content={"success": True, "data": res})


@router.post("/{id}/reorder")
async def admin_instance_reorder(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    body = await request.json()
    item_type = body.get("type", "asset")
    ordered_ids = body.get("ordered_ids", [])

    res = await reorder_items(
        db,
        app_instance_id=id,
        item_type=item_type,
        ordered_ids=ordered_ids,
        start=max(0, int(body.get("start") or 0)),
    )
    return JSONResponse(status_code=200, content={"success": True, "data": res})


@router.get("/{id}/unresolved")
async def admin_instance_unresolved(
    request: Request, id: str, db: AsyncIOMotorDatabase = Depends(get_db)
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    instance = await get_app_instance(db, instance_id=id)
    unresolved = await get_unresolved_references(db, app_instance_id=id)

    return templates.TemplateResponse(
        request=request,
        name="instances/unresolved.html",
        context={
            "session": session,
            "instance": instance,
            "unresolved": unresolved,
            "active_tab": "instances",
        },
    )


@router.post("/{id}/prune-unresolved")
async def admin_instance_prune_all_unresolved(
    request: Request,
    id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return JSONResponse(status_code=401, content={"success": False, "message": "Unauthorized"})

    unresolved = await get_unresolved_references(db, app_instance_id=id)

    # Permanently delete all unresolved reference documents
    cat_ids = [to_object_id(c["reference_id"]) for c in unresolved.get("categories", []) if c.get("reference_id")]
    if cat_ids:
        await db[INSTANCE_CATEGORIES].delete_many({"_id": {"$in": cat_ids}})

    sub_ids = [to_object_id(s["reference_id"]) for s in unresolved.get("subcategories", []) if s.get("reference_id")]
    if sub_ids:
        await db[INSTANCE_SUBCATEGORIES].delete_many({"_id": {"$in": sub_ids}})

    asset_ids = [to_object_id(a["reference_id"]) for a in unresolved.get("assets", []) if a.get("reference_id")]
    if asset_ids:
        await db[INSTANCE_ASSETS].delete_many({"_id": {"$in": asset_ids}})

    return JSONResponse(
        status_code=200,
        content={"success": True, "pruned_count": unresolved.get("total_unresolved", 0)},
    )


@router.post("/{id}/delete")
async def admin_delete_instance(
    request: Request, id: str, db: AsyncIOMotorDatabase = Depends(get_db)
) -> Response:
    session = get_current_admin_session(request)
    if not session:
        return RedirectResponse(url="/admin/login", status_code=303)

    await delete_app_instance(db, instance_id=id)
    return RedirectResponse(url="/admin/instances", status_code=303)
