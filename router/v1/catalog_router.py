"""Client-facing catalog tree read and asset view/download event tracking endpoints."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field

from analytics.counters import increment_asset_counter, increment_asset_counters_batch
from authorization.instance_guard import get_instance_filter, require_instance_access
from authorization.scopes import require_scope
from controller.catalog_controller import (
    decorate_catalog_media_urls,
    etag_matches,
    get_cached_catalog_payload,
    get_instance_catalog,
    get_resolved_single_asset,
)
from router.deps import get_db
from router.v1._instance_catalog_routes import register_instance_catalog_read_routes
from utils.errors import NotFoundError

router = APIRouter(prefix="/instance/{id}", tags=["Client Catalog & Tracking"], dependencies=[Depends(require_instance_access)])


class TrackEventPayload(BaseModel):
    event: Literal["view", "download"] = Field(..., description="'view' or 'download'")


class BatchTrackItem(BaseModel):
    assetId: str = Field(..., min_length=1)
    event: Literal["view", "download"]
    count: int = Field(default=1, ge=1, le=1000)


class BatchTrackPayload(BaseModel):
    events: list[BatchTrackItem] = Field(..., max_length=200)


@router.get("/catalog", dependencies=[Depends(require_scope("assets:read"))])
async def get_instance_catalog_endpoint(
    id: str,
    request: Request,
    compact: bool = Query(default=False, description="Opt-in lightweight list mode omitting more_fields and overrides"),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> Response:
    """Retrieve full resolved catalog for a specific app instance.

    Enforces data layer instance isolation via get_instance_filter.
    Supports conditional HTTP caching via ETag / If-None-Match.
    """
    get_instance_filter(request, target_instance_id=id)
    payload, etag = await get_cached_catalog_payload(
        db,
        id,
        "catalog",
        (compact,),
        lambda: get_instance_catalog(db, app_instance_id=id, compact=compact),
    )
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return JSONResponse(content=payload, headers=headers)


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
    return decorate_catalog_media_urls(doc)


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


@router.post("/track/batch", dependencies=[Depends(require_scope("assets:read"))])
async def track_asset_events_batch_endpoint(
    id: str,
    payload: BatchTrackPayload,
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Opt-in batch tracking endpoint allowing client apps to flush buffered view/download events."""
    get_instance_filter(request, target_instance_id=id)
    return await increment_asset_counters_batch(
        db,
        app_instance_id=id,
        events=[item.model_dump() for item in payload.events],
    )
