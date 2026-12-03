"""Atomic views and downloads tracking for instance assets."""

from collections import defaultdict
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import UpdateOne

from database.collections import INSTANCE_ASSETS
from utils.errors import NotFoundError
from utils.ids import to_object_id


async def increment_asset_counter(
    db: AsyncIOMotorDatabase,
    app_instance_id: str,
    asset_id: str,
    event_type: str,
) -> dict[str, int]:
    """Atomically increment views or downloads counter on the instance asset document."""
    inst_oid = to_object_id(app_instance_id)
    asset_oid = to_object_id(asset_id)

    field = "views" if event_type.lower() == "view" else "downloads"

    # Match by either reference row _id or source_id
    query = {
        "app_instance_id": inst_oid,
        "$or": [{"_id": asset_oid}, {"source_id": asset_oid}],
        "deleted_at": None,
    }

    res = await db[INSTANCE_ASSETS].find_one_and_update(
        query,
        {"$inc": {field: 1}},
        projection={"views": 1, "downloads": 1},
        return_document=True,
    )

    if not res:
        raise NotFoundError("Referenced asset not found in this app instance")

    try:
        from analytics.recorder import enqueue_analytics_event
        from utils.datetimes import utc_now

        enqueue_analytics_event(
            {
                "path_template": "/api/v1/instance/{id}/assets/{assetId}/track",
                "method": "POST",
                "status_code": 200,
                "duration_ms": 0.0,
                "app_instance_id": str(app_instance_id),
                "asset_id": str(asset_id),
                "event_type": event_type.lower(),
                "ts": utc_now(),
            }
        )
    except Exception:
        pass

    return {
        "views": res.get("views", 0),
        "downloads": res.get("downloads", 0),
    }


async def increment_asset_counters_batch(
    db: AsyncIOMotorDatabase,
    app_instance_id: str,
    events: list[dict[str, Any]],
) -> dict[str, int]:
    """Increment views/downloads for a batch of asset tracking events in a single bulk_write."""
    if not events:
        return {"processed": 0, "matched": 0, "views_added": 0, "downloads_added": 0}

    inst_oid = to_object_id(app_instance_id)
    grouped: dict[str, dict[str, int]] = defaultdict(lambda: {"views": 0, "downloads": 0})
    for ev in events:
        aid = str(ev.get("assetId") or ev.get("asset_id") or "").strip()
        etype = str(ev.get("event") or "").strip().lower()
        if not aid or etype not in ("view", "download"):
            continue
        cnt = max(1, min(int(ev.get("count") or 1), 1000))
        grouped[aid]["views" if etype == "view" else "downloads"] += cnt

    ops: list[UpdateOne] = []
    total_views = 0
    total_downloads = 0
    for aid, deltas in grouped.items():
        try:
            a_oid = to_object_id(aid)
        except Exception:
            continue
        inc_doc: dict[str, int] = {}
        if deltas["views"]:
            inc_doc["views"] = deltas["views"]
            total_views += deltas["views"]
        if deltas["downloads"]:
            inc_doc["downloads"] = deltas["downloads"]
            total_downloads += deltas["downloads"]
        if inc_doc:
            ops.append(
                UpdateOne(
                    {
                        "app_instance_id": inst_oid,
                        "$or": [{"_id": a_oid}, {"source_id": a_oid}],
                        "deleted_at": None,
                    },
                    {"$inc": inc_doc},
                )
            )

    matched = 0
    if ops:
        result = await db[INSTANCE_ASSETS].bulk_write(ops, ordered=False)
        matched = int(getattr(result, "matched_count", 0))

    try:
        from analytics.recorder import enqueue_analytics_event
        from utils.datetimes import utc_now

        now = utc_now()
        for aid, deltas in grouped.items():
            for field, etype in (("views", "view"), ("downloads", "download")):
                if deltas[field] > 0:
                    enqueue_analytics_event(
                        {
                            "path_template": "/api/v1/instance/{id}/track/batch",
                            "method": "POST",
                            "status_code": 200,
                            "duration_ms": 0.0,
                            "app_instance_id": str(app_instance_id),
                            "asset_id": aid,
                            "event_type": etype,
                            "ts": now,
                        }
                    )
    except Exception:
        pass

    return {
        "processed": len(grouped),
        "matched": matched,
        "views_added": total_views,
        "downloads_added": total_downloads,
    }
