"""Materialized instance asset fields, catalog_version tracking, and safe dual-read helpers."""

import logging
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import UpdateOne

from config.settings import settings
from database.collections import (
    APP_INSTANCES,
    ASSETS,
    INSTANCE_ASSETS,
    INSTANCE_CATEGORIES,
    INSTANCE_SUBCATEGORIES,
    INSTANCE_SUPER_CATEGORIES,
)
from utils.asset_types import compute_asset_types
from utils.ids import to_object_id
from utils.perf_cache import (
    catalog_response_cache,
    instance_version_cache,
    invalidate_instance_caches,
    materialized_ready_cache,
)

logger = logging.getLogger(__name__)


def compute_instance_asset_materialized(
    central_doc: dict[str, Any] | None,
    instance_doc: dict[str, Any],
) -> dict[str, Any]:
    """Compute indexed resolved fields for an instance_assets document."""
    cen = central_doc or {}
    ov = instance_doc.get("overrides") if isinstance(instance_doc.get("overrides"), dict) else {}

    central_deleted = bool(central_doc is not None and central_doc.get("deleted_at") is not None)
    eff_name = ov["name"] if "name" in ov else cen.get("name")
    eff_enabled = bool(ov["is_enabled"]) if "is_enabled" in ov else bool(instance_doc.get("is_enabled", True))
    eff_created = instance_doc.get("created_at") or cen.get("created_at")

    if "tags" in ov and isinstance(ov["tags"], list):
        eff_tags = list(ov["tags"])
    elif isinstance(instance_doc.get("tags"), list):
        eff_tags = list(instance_doc["tags"])
    elif isinstance(cen.get("tags"), list):
        eff_tags = list(cen["tags"])
    else:
        eff_tags = []

    eff_thumb = ov.get("thumbnail_url") if "thumbnail_url" in ov else cen.get("thumbnail_url")
    eff_more = ov.get("more_fields") if "more_fields" in ov else cen.get("more_fields")
    asset_types = compute_asset_types(eff_more if isinstance(eff_more, dict) else {}, eff_thumb)

    return {
        "resolved_v": 1,
        "central_deleted": central_deleted,
        "effective_name": eff_name,
        "effective_is_enabled": eff_enabled,
        "effective_tags": eff_tags,
        "effective_created_at": eff_created,
        "asset_types": asset_types,
    }


async def get_instance_catalog_version(db: AsyncIOMotorDatabase, instance_id: str) -> int:
    """Return the instance's monotonic catalog_version (cached briefly in-process)."""
    inst_str = str(instance_id)
    cached = instance_version_cache.get(inst_str)
    if cached is not None:
        return int(cached)
    try:
        oid = to_object_id(inst_str)
    except Exception:
        return 0
    doc = await db[APP_INSTANCES].find_one({"_id": oid}, {"catalog_version": 1})
    version = int(doc.get("catalog_version") or 0) if doc else 0
    instance_version_cache.set(inst_str, version)
    return version


async def bump_instance_catalog_version(
    db: AsyncIOMotorDatabase,
    instance_ids: str | ObjectId | list[str | ObjectId],
) -> None:
    """Atomically increment catalog_version on one or more app instances and evict local cache."""
    raw_list = instance_ids if isinstance(instance_ids, list) else [instance_ids]
    oids: list[ObjectId] = []
    for raw in raw_list:
        if not raw:
            continue
        try:
            oid = to_object_id(raw)
            oids.append(oid)
            invalidate_instance_caches(str(oid))
        except Exception:
            continue
    if not oids:
        return
    if len(oids) == 1:
        await db[APP_INSTANCES].update_one({"_id": oids[0]}, {"$inc": {"catalog_version": 1}})
    else:
        await db[APP_INSTANCES].update_many({"_id": {"$in": oids}}, {"$inc": {"catalog_version": 1}})


async def bump_all_instance_catalog_versions(db: AsyncIOMotorDatabase) -> None:
    """Increment catalog_version across all app instances (used after central bulk/reorder ops)."""
    await db[APP_INSTANCES].update_many({}, {"$inc": {"catalog_version": 1}})
    instance_version_cache.clear()
    catalog_response_cache.clear()


async def bump_catalog_versions_for_central(
    db: AsyncIOMotorDatabase,
    *,
    asset_ids: list[ObjectId] | None = None,
    sub_ids: list[ObjectId] | None = None,
    cat_ids: list[ObjectId] | None = None,
    super_ids: list[ObjectId] | None = None,
) -> None:
    """Find app instances referencing any of the given central IDs and bump their catalog_version."""
    affected: set[ObjectId] = set()
    lookups = (
        (INSTANCE_ASSETS, asset_ids),
        (INSTANCE_SUBCATEGORIES, sub_ids),
        (INSTANCE_CATEGORIES, cat_ids),
        (INSTANCE_SUPER_CATEGORIES, super_ids),
    )
    for coll, ids in lookups:
        if ids:
            insts = await db[coll].distinct(
                "app_instance_id", {"source_id": {"$in": ids}, "deleted_at": None}
            )
            for i in insts:
                if i:
                    try:
                        affected.add(to_object_id(i))
                    except Exception:
                        pass
    if affected:
        await bump_instance_catalog_version(db, list(affected))


async def sync_instance_assets_for_central_asset(
    db: AsyncIOMotorDatabase,
    central_asset_id: str | ObjectId,
    central_doc: dict[str, Any] | None = None,
) -> int:
    """Update materialized fields on all live instance_assets referencing a central asset."""
    oid = to_object_id(central_asset_id)
    if central_doc is None:
        central_doc = await db[ASSETS].find_one({"_id": oid})

    cursor = db[INSTANCE_ASSETS].find(
        {"source_id": oid, "deleted_at": None},
        {"_id": 1, "app_instance_id": 1, "overrides": 1, "is_enabled": 1, "tags": 1, "created_at": 1},
    )
    rows = await cursor.to_list(length=None)
    if not rows:
        return 0

    ops: list[UpdateOne] = []
    inst_ids: set[ObjectId] = set()
    for row in rows:
        mat = compute_instance_asset_materialized(central_doc, row)
        ops.append(UpdateOne({"_id": row["_id"]}, {"$set": mat}))
        if row.get("app_instance_id"):
            try:
                inst_ids.add(to_object_id(row["app_instance_id"]))
            except Exception:
                pass

    for start in range(0, len(ops), 500):
        await db[INSTANCE_ASSETS].bulk_write(ops[start : start + 500], ordered=False)

    if inst_ids:
        await bump_instance_catalog_version(db, list(inst_ids))
    return len(ops)


async def refresh_instance_asset_materialized(
    db: AsyncIOMotorDatabase,
    instance_doc: dict[str, Any],
) -> None:
    """Recompute and persist materialized fields for a single instance_assets row."""
    if not instance_doc or "_id" not in instance_doc:
        return
    central_doc = None
    if instance_doc.get("source_id") is not None:
        try:
            central_doc = await db[ASSETS].find_one({"_id": to_object_id(instance_doc["source_id"])})
        except Exception:
            central_doc = None
    mat = compute_instance_asset_materialized(central_doc, instance_doc)
    await db[INSTANCE_ASSETS].update_one({"_id": instance_doc["_id"]}, {"$set": mat})
    if instance_doc.get("app_instance_id") is not None:
        await bump_instance_catalog_version(db, instance_doc["app_instance_id"])


async def instance_is_materialized(db: AsyncIOMotorDatabase, inst_oid: ObjectId) -> bool:
    """Return True if fast materialized reads are enabled and all live rows for this app are materialized.

    Safe mid-migration guard: if any row lacks resolved_v == 1 (before backfill completes on a live server),
    returns False so reads automatically stay on the legacy path with zero missing or deleted rows.
    """
    if not settings.USE_MATERIALIZED_CATALOG_READS:
        return False
    key = str(inst_oid)
    cached = materialized_ready_cache.get(key)
    if cached is not None:
        return bool(cached)
    unmaterialized = await db[INSTANCE_ASSETS].find_one(
        {"app_instance_id": inst_oid, "deleted_at": None, "resolved_v": {"$ne": 1}},
        {"_id": 1},
    )
    ready = unmaterialized is None
    materialized_ready_cache.set(key, ready, ttl=60.0 if ready else 15.0)
    return ready
