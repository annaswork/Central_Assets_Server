"""Client-facing catalog tree read and asset view/download event tracking endpoints."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

from analytics.counters import increment_asset_counter
from authorization.instance_guard import get_instance_filter, require_instance_access
from authorization.scopes import require_scope
from controller.catalog_controller import get_instance_catalog, get_resolved_single_asset
from router.deps import get_db
from router.v1._instance_catalog_routes import register_instance_catalog_read_routes
from utils.errors import NotFoundError

router = APIRouter(prefix="/instance/{id}", tags=["Client Catalog & Tracking"], dependencies=[Depends(require_instance_access)])


class TrackEventPayload(BaseModel):
    event: Literal["view", "download"] = Field(..., description="'view' or 'download'")


@router.get("/catalog", dependencies=[Depends(require_scope("assets:read"))])
async def get_instance_catalog_endpoint(
    id: str,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve full resolved catalog for a specific app instance.

    Enforces data layer instance isolation via get_instance_filter.
    """
    get_instance_filter(request, target_instance_id=id)
    return await get_instance_catalog(db, app_instance_id=id)


register_instance_catalog_read_routes(router)


@router.get("/assets/{assetId}", dependencies=[Depends(require_scope("assets:read"))])
async def get_instance_single_asset_endpoint(
    id: str,
    assetId: str,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve single resolved asset for a specific app instance."""
    get_instance_filter(request, target_instance_id=id)
    doc = await get_resolved_single_asset(db, app_instance_id=id, asset_id=assetId)
    if not doc:
        raise NotFoundError("Referenced asset not found in this app instance")
    return doc


@router.post("/assets/{assetId}/track", dependencies=[Depends(require_scope("assets:read"))])
async def track_asset_event_endpoint(
    id: str,
    assetId: str,
    payload: TrackEventPayload,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Increment asset view or download counter in the app instance."""
    get_instance_filter(request, target_instance_id=id)
    request.state.tracking_event_type = payload.event
    return await increment_asset_counter(
        db, app_instance_id=id, asset_id=assetId, event_type=payload.event
    )
