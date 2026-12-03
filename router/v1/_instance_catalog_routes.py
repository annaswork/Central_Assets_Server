"""Shared paginated instance-scoped catalog read endpoints."""

from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorDatabase

from authorization.instance_guard import get_instance_filter
from authorization.scopes import require_scope
from controller.catalog_controller import (
    etag_matches,
    get_cached_catalog_payload,
    get_resolved_assets_page,
    get_resolved_categories_page,
    get_resolved_subcategories_page,
    get_resolved_super_categories_page,
)
from router.deps import InstancePageRequest, get_db, get_optional_instance_pagination
from utils.responses import instance_paginated_response


async def _cached_paginated_response(
    db: AsyncIOMotorDatabase,
    request: Request,
    instance_id: str,
    endpoint_key: str,
    query_key: tuple[Any, ...],
    builder: Any,
    *,
    use_cache: bool = True,
) -> Response:
    page_data, etag = await get_cached_catalog_payload(
        db,
        instance_id,
        endpoint_key,
        query_key,
        builder,
        use_cache=use_cache,
    )
    cache_headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if use_cache and etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=cache_headers)
    return instance_paginated_response(page_data, extra_headers=cache_headers)


def register_instance_catalog_read_routes(router: APIRouter) -> None:
    """Register paginated super-category, category, subcategory, and asset read routes on *router*."""

    @router.get("/super-categories", dependencies=[Depends(require_scope("categories:read"))])
    async def get_instance_super_categories_endpoint(
        id: str,
        request: Request,
        only_enabled: bool = Query(default=False),
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> Response:
        """Resolved super categories (optional level above categories) for an app instance."""
        get_instance_filter(request, target_instance_id=id)
        return await _cached_paginated_response(
            db,
            request,
            id,
            "super-categories",
            (only_enabled, pagination.page, pagination.page_size),
            lambda: get_resolved_super_categories_page(
                db,
                app_instance_id=id,
                only_enabled=only_enabled,
                page=pagination.page,
                page_size=pagination.page_size,
            ),
        )

    @router.get("/categories", dependencies=[Depends(require_scope("categories:read"))])
    async def get_instance_categories_endpoint(
        id: str,
        request: Request,
        only_enabled: bool = Query(default=False),
        superCategoryId: str | None = Query(default=None),
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> Response:
        """Retrieve resolved categories for a specific app instance."""
        get_instance_filter(request, target_instance_id=id)
        return await _cached_paginated_response(
            db,
            request,
            id,
            "categories",
            (only_enabled, superCategoryId, pagination.page, pagination.page_size),
            lambda: get_resolved_categories_page(
                db,
                app_instance_id=id,
                only_enabled=only_enabled,
                super_category_id=superCategoryId,
                page=pagination.page,
                page_size=pagination.page_size,
            ),
        )

    @router.get("/subcategories", dependencies=[Depends(require_scope("categories:read"))])
    async def get_instance_subcategories_endpoint(
        id: str,
        request: Request,
        categoryId: str | None = Query(default=None),
        only_enabled: bool = Query(default=False),
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> Response:
        """Retrieve resolved subcategories for a specific app instance."""
        get_instance_filter(request, target_instance_id=id)
        return await _cached_paginated_response(
            db,
            request,
            id,
            "subcategories",
            (categoryId, only_enabled, pagination.page, pagination.page_size),
            lambda: get_resolved_subcategories_page(
                db,
                app_instance_id=id,
                category_id=categoryId,
                only_enabled=only_enabled,
                page=pagination.page,
                page_size=pagination.page_size,
            ),
        )

    @router.get("/assets", dependencies=[Depends(require_scope("assets:read"))])
    async def get_instance_assets_endpoint(
        id: str,
        request: Request,
        categoryId: str | None = Query(default=None),
        subCategoryId: str | None = Query(default=None),
        only_enabled: bool = Query(default=False),
        sort: str | None = Query(default=None),
        order: str | None = Query(default=None),
        tag: str | None = Query(default=None, description="Filter assets by tag"),
        updated_since: str | None = Query(default=None, description="Opt-in ISO-8601 delta sync timestamp"),
        compact: bool = Query(default=False, description="Opt-in lightweight mode omitting more_fields and overrides"),
        include_total: bool = Query(default=True, description="Set false to skip count_documents for infinite scroll"),
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> Response:
        """Retrieve resolved assets for a specific app instance."""
        get_instance_filter(request, target_instance_id=id)
        s_clean = (sort or "").strip().lower()
        is_counter_sort = s_clean in ("views", "most_viewed", "downloads", "most_downloaded")
        return await _cached_paginated_response(
            db,
            request,
            id,
            "assets",
            (
                categoryId,
                subCategoryId,
                only_enabled,
                sort,
                order,
                tag,
                updated_since,
                compact,
                include_total,
                pagination.page,
                pagination.page_size,
            ),
            lambda: get_resolved_assets_page(
                db,
                app_instance_id=id,
                category_id=categoryId,
                sub_category_id=subCategoryId,
                only_enabled=only_enabled,
                sort=sort,
                order=order,
                tag=tag,
                page=pagination.page,
                page_size=pagination.page_size,
                updated_since=updated_since,
                compact=compact,
                include_total=include_total,
            ),
            use_cache=not is_counter_sort,
        )
