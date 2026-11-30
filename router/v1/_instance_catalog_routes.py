"""Shared paginated instance-scoped catalog read endpoints."""

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorDatabase

from authorization.instance_guard import get_instance_filter
from authorization.scopes import require_scope
from controller.catalog_controller import (
    get_resolved_assets_page,
    get_resolved_categories_page,
    get_resolved_subcategories_page,
    get_resolved_super_categories_page,
)
from router.deps import InstancePageRequest, get_db, get_optional_instance_pagination
from utils.responses import instance_paginated_response


def register_instance_catalog_read_routes(router: APIRouter) -> None:
    """Register paginated super-category, category, subcategory, and asset read routes on *router*."""

    @router.get("/super-categories", dependencies=[Depends(require_scope("categories:read"))])
    async def get_instance_super_categories_endpoint(
        id: str,
        request: Request,
        only_enabled: bool = Query(default=False),
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> JSONResponse:
        """Resolved super categories (optional level above categories) for an app instance."""
        get_instance_filter(request, target_instance_id=id)
        data = await get_resolved_super_categories_page(
            db,
            app_instance_id=id,
            only_enabled=only_enabled,
            page=pagination.page,
            page_size=pagination.page_size,
        )
        return instance_paginated_response(data)

    @router.get("/categories", dependencies=[Depends(require_scope("categories:read"))])
    async def get_instance_categories_endpoint(
        id: str,
        request: Request,
        only_enabled: bool = Query(default=False),
        superCategoryId: str | None = Query(default=None),
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> JSONResponse:
        """Retrieve resolved categories for a specific app instance."""
        get_instance_filter(request, target_instance_id=id)
        data = await get_resolved_categories_page(
            db,
            app_instance_id=id,
            only_enabled=only_enabled,
            super_category_id=superCategoryId,
            page=pagination.page,
            page_size=pagination.page_size,
        )
        return instance_paginated_response(data)

    @router.get("/subcategories", dependencies=[Depends(require_scope("categories:read"))])
    async def get_instance_subcategories_endpoint(
        id: str,
        request: Request,
        categoryId: str | None = Query(default=None),
        only_enabled: bool = Query(default=False),
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> JSONResponse:
        """Retrieve resolved subcategories for a specific app instance."""
        get_instance_filter(request, target_instance_id=id)
        data = await get_resolved_subcategories_page(
            db,
            app_instance_id=id,
            category_id=categoryId,
            only_enabled=only_enabled,
            page=pagination.page,
            page_size=pagination.page_size,
        )
        return instance_paginated_response(data)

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
        pagination: InstancePageRequest = Depends(get_optional_instance_pagination),
        db: AsyncIOMotorDatabase = Depends(get_db),
    ) -> JSONResponse:
        """Retrieve resolved assets for a specific app instance."""
        get_instance_filter(request, target_instance_id=id)
        data = await get_resolved_assets_page(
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
        )
        return instance_paginated_response(data)
