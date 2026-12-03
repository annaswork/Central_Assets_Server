"""Online, throttled backfill script populating resolved_v materialized fields on instance_assets.

Safe to run against a live production MongoDB while traffic is served:
processes rows in chunks of 500 with brief pauses between batches.

Usage:
    .venv/bin/python -m scripts.backfill_instance_materialized
"""

import asyncio
import logging

from pymongo import UpdateOne

from database.collections import APP_INSTANCES, ASSETS, INSTANCE_ASSETS
from database.connection import close_database, get_database
from database.materialized import compute_instance_asset_materialized
from utils.perf_cache import invalidate_all_caches

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def backfill_instance_materialized(
    db=None,
    *,
    batch_size: int = 500,
    pause_seconds: float = 0.05,
    force: bool = False,
) -> dict[str, int]:
    """Backfill materialized fields on instance_assets in throttled batches."""
    should_close = False
    if db is None:
        db = get_database()
        should_close = True

    query: dict = {} if force else {"resolved_v": {"$ne": 1}}
    updated_assets = 0
    last_id = None

    try:
        while True:
            page_query = dict(query)
            if force and last_id is not None:
                page_query["_id"] = {"$gt": last_id}
            rows = await (
                db[INSTANCE_ASSETS]
                .find(
                    page_query,
                    {
                        "_id": 1,
                        "source_id": 1,
                        "overrides": 1,
                        "is_enabled": 1,
                        "tags": 1,
                        "created_at": 1,
                    },
                )
                .sort("_id", 1)
                .limit(batch_size)
                .to_list(length=batch_size)
            )
            if not rows:
                break
            last_id = rows[-1]["_id"]

            source_ids = list({r["source_id"] for r in rows if r.get("source_id") is not None})
            central_map = {}
            if source_ids:
                central_docs = await (
                    db[ASSETS]
                    .find(
                        {"_id": {"$in": source_ids}},
                        {
                            "_id": 1,
                            "name": 1,
                            "deleted_at": 1,
                            "tags": 1,
                            "created_at": 1,
                            "thumbnail_url": 1,
                            "more_fields": 1,
                        },
                    )
                    .to_list(length=len(source_ids))
                )
                central_map = {c["_id"]: c for c in central_docs}

            ops = [
                UpdateOne(
                    {"_id": row["_id"]},
                    {"$set": compute_instance_asset_materialized(central_map.get(row.get("source_id")), row)},
                )
                for row in rows
            ]
            if ops:
                await db[INSTANCE_ASSETS].bulk_write(ops, ordered=False)
                updated_assets += len(ops)

            if len(rows) < batch_size:
                break
            if pause_seconds > 0:
                await asyncio.sleep(pause_seconds)

        # Ensure app_instances carry a baseline catalog_version
        await db[APP_INSTANCES].update_many(
            {"catalog_version": {"$exists": False}},
            {"$set": {"catalog_version": 1}},
        )
        invalidate_all_caches()
        logger.info("Backfill complete: %d instance_assets rows materialized.", updated_assets)
        return {"updated_assets": updated_assets}
    finally:
        if should_close:
            await close_database()


if __name__ == "__main__":
    asyncio.run(backfill_instance_materialized())
