"""Admin panel view data assembler for Jinja2 templates."""

import asyncio

from motor.motor_asyncio import AsyncIOMotorDatabase

from database.collections import (
    API_KEYS,
    APP_INSTANCES,
    ASSETS,
    CATEGORIES,
    SUBCATEGORIES,
)
from utils.perf_cache import dashboard_cache


async def get_dashboard_counts(db: AsyncIOMotorDatabase) -> dict[str, int]:
    """Retrieve overall asset platform metrics for admin dashboard (cached briefly + parallelized)."""
    cached = dashboard_cache.get(("admin_counts",))
    if cached is not None:
        return dict(cached)

    cat_count, sub_count, asset_count, instance_count, active_keys_count = await asyncio.gather(
        db[CATEGORIES].count_documents({"deleted_at": None}),
        db[SUBCATEGORIES].count_documents({"deleted_at": None}),
        db[ASSETS].count_documents({"deleted_at": None}),
        db[APP_INSTANCES].count_documents({}),
        db[API_KEYS].count_documents({"is_active": True}),
    )

    counts = {
        "categories": cat_count,
        "subcategories": sub_count,
        "assets": asset_count,
        "app_instances": instance_count,
        "active_keys": active_keys_count,
    }
    dashboard_cache.set(("admin_counts",), counts, ttl=15.0)
    return dict(counts)
