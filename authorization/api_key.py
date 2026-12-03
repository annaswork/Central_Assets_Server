"""API key issuance, lookup, validation, rotation, and revocation."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import UpdateOne

from authorization.encryption import encrypt_api_key, generate_key_pair, verify_secret
from config.settings import settings
from database.collections import API_KEYS
from database.connection import get_database
from database.models.api_key import ApiKeyInDB, ApiKeyOut
from utils.datetimes import utc_now
from utils.errors import NotFoundError, UnauthorizedError
from utils.ids import to_object_id
from utils.perf_cache import api_key_cache

logger = logging.getLogger(__name__)

_pending_last_used: dict[ObjectId, datetime] = {}
_flusher_task: asyncio.Task[None] | None = None
_flusher_stop = asyncio.Event()


def invalidate_api_key_cache(key_prefix: str | None = None) -> None:
    """Invalidate a cached API key record (or all cached keys when key_prefix is None)."""
    if key_prefix:
        api_key_cache.delete(key_prefix)
    else:
        api_key_cache.clear()


def _record_api_key_usage(key_oid: ObjectId) -> None:
    """Queue last_used_at update in memory for periodic batch flushing."""
    _pending_last_used[key_oid] = utc_now()


async def flush_api_key_usage(db: AsyncIOMotorDatabase | None = None) -> int:
    """Flush queued last_used_at updates to MongoDB in a single bulk_write."""
    if not _pending_last_used:
        return 0
    snapshot = dict(_pending_last_used)
    _pending_last_used.clear()
    database = db if db is not None else get_database()
    ops = [
        UpdateOne({"_id": oid}, {"$set": {"last_used_at": ts}})
        for oid, ts in snapshot.items()
    ]
    if not ops:
        return 0
    try:
        await database[API_KEYS].bulk_write(ops, ordered=False)
        return len(ops)
    except Exception as exc:
        logger.warning(f"Failed to flush API key last_used_at batch: {exc}")
        return 0


async def _api_key_flusher_loop(db: AsyncIOMotorDatabase) -> None:
    interval = max(1.0, float(settings.API_KEY_LAST_USED_FLUSH_SECONDS))
    while not _flusher_stop.is_set():
        try:
            await asyncio.wait_for(_flusher_stop.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            await flush_api_key_usage(db)


def start_api_key_flusher(db: AsyncIOMotorDatabase | None = None) -> None:
    """Start background task that flushes API key last_used_at timestamps."""
    global _flusher_task
    _flusher_stop.clear()
    database = db if db is not None else get_database()
    _flusher_task = asyncio.create_task(_api_key_flusher_loop(database))


async def stop_api_key_flusher(db: AsyncIOMotorDatabase | None = None) -> None:
    """Stop flusher task and persist any remaining last_used_at timestamps."""
    global _flusher_task
    _flusher_stop.set()
    if _flusher_task:
        _flusher_task.cancel()
        try:
            await _flusher_task
        except asyncio.CancelledError:
            pass
        _flusher_task = None
    await flush_api_key_usage(db)


async def issue_api_key(
    db: AsyncIOMotorDatabase,
    name: str,
    app_instance_id: str | None = None,
    scopes: list[str] | None = None,
    rate_limit_per_min: int = 60,
    app_surge_ceiling_per_min: int = 10000,
    expires_at: datetime | None = None,
) -> ApiKeyOut:
    """Issue a new API key, revealing the full key secret exactly once."""
    full_key, key_prefix, secret_hash = generate_key_pair()
    encrypted_key = encrypt_api_key(full_key)
    now = utc_now()

    doc = {
        "name": name,
        "key_prefix": key_prefix,
        "secret_hash": secret_hash,
        "encrypted_key": encrypted_key,
        "app_instance_id": to_object_id(app_instance_id) if app_instance_id else None,
        "scopes": scopes or [],
        "rate_limit_per_min": rate_limit_per_min,
        "app_surge_ceiling_per_min": app_surge_ceiling_per_min,
        "is_active": True,
        "last_used_at": None,
        "expires_at": expires_at,
        "revoked_at": None,
        "created_at": now,
        "updated_at": now,
    }

    res = await db[API_KEYS].insert_one(doc)
    doc["_id"] = res.inserted_id
    doc["id"] = str(res.inserted_id)
    doc["app_instance_id"] = str(doc["app_instance_id"]) if doc.get("app_instance_id") else None
    doc["full_key"] = full_key

    return ApiKeyOut(**doc)


async def verify_api_key(db: AsyncIOMotorDatabase, raw_key: str) -> ApiKeyInDB:
    """Verify an incoming X-API-Key string against stored hashed keys.

    Key structure: ak_<env>_<22char_id>_<32char_secret>
    """
    if not raw_key or not raw_key.startswith("ak_"):
        raise UnauthorizedError("Missing or invalid API key format")

    parts = raw_key.split("_")
    # Expected parts: ["ak", <env>, <id>, <secret>]
    if len(parts) != 4:
        raise UnauthorizedError("Malformed API key structure")

    key_prefix = f"{parts[0]}_{parts[1]}_{parts[2]}"
    secret = parts[3]

    doc: dict[str, Any] | None = api_key_cache.get(key_prefix)
    from_cache = doc is not None
    if doc is None:
        doc = await db[API_KEYS].find_one({"key_prefix": key_prefix})
        if not doc:
            raise UnauthorizedError("Invalid API key")

    if not doc.get("is_active", False):
        if from_cache:
            api_key_cache.delete(key_prefix)
        raise UnauthorizedError("API key has been deactivated or revoked")

    if doc.get("revoked_at") is not None:
        if from_cache:
            api_key_cache.delete(key_prefix)
        raise UnauthorizedError("API key has been revoked")

    expires_at = doc.get("expires_at")
    if expires_at is not None:
        now = datetime.now(timezone.utc)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at < now:
            if from_cache:
                api_key_cache.delete(key_prefix)
            raise UnauthorizedError("API key has expired")

    if not verify_secret(secret, doc["secret_hash"]):
        raise UnauthorizedError("Invalid API key")

    if not from_cache:
        api_key_cache.set(key_prefix, dict(doc))

    # Queue last_used_at update instead of writing synchronously on every request
    _record_api_key_usage(doc["_id"])

    return ApiKeyInDB(**doc)


async def rotate_api_key(
    db: AsyncIOMotorDatabase, key_id: str, grace_period_hours: int = 24
) -> tuple[ApiKeyOut, ApiKeyOut]:
    """Rotate an API key: issues a replacement and schedules previous key expiration."""
    oid = to_object_id(key_id)
    existing = await db[API_KEYS].find_one({"_id": oid})
    if not existing:
        raise NotFoundError("API key not found")

    new_key = await issue_api_key(
        db,
        name=f"{existing['name']} (Rotated)",
        app_instance_id=(
            str(existing["app_instance_id"]) if existing.get("app_instance_id") else None
        ),
        scopes=existing.get("scopes", []),
        rate_limit_per_min=existing.get("rate_limit_per_min", 60),
        app_surge_ceiling_per_min=existing.get("app_surge_ceiling_per_min", 10000),
    )

    # Set grace period expiry on old key
    grace_expiry = utc_now() + timedelta(hours=grace_period_hours)
    await db[API_KEYS].update_one(
        {"_id": oid},
        {"$set": {"expires_at": grace_expiry, "updated_at": utc_now()}},
    )
    invalidate_api_key_cache(existing.get("key_prefix"))
    existing["expires_at"] = grace_expiry
    existing["id"] = str(existing["_id"])

    return new_key, ApiKeyOut(**existing)


async def revoke_api_key(db: AsyncIOMotorDatabase, key_id: str) -> bool:
    """Immediately revoke an API key."""
    oid = to_object_id(key_id)
    now = utc_now()
    existing = await db[API_KEYS].find_one({"_id": oid}, {"key_prefix": 1})
    res = await db[API_KEYS].update_one(
        {"_id": oid},
        {"$set": {"is_active": False, "is_revoked": True, "revoked_at": now, "updated_at": now}},
    )
    if res.matched_count == 0:
        raise NotFoundError("API key not found")
    invalidate_api_key_cache(existing.get("key_prefix") if existing else None)
    return True


async def delete_api_key(db: AsyncIOMotorDatabase, key_id: str) -> bool:
    """Permanently delete an API key."""
    oid = to_object_id(key_id)
    existing = await db[API_KEYS].find_one({"_id": oid}, {"key_prefix": 1})
    res = await db[API_KEYS].delete_one({"_id": oid})
    if res.deleted_count == 0:
        raise NotFoundError("API key not found")
    invalidate_api_key_cache(existing.get("key_prefix") if existing else None)
    return True


async def activate_api_key(db: AsyncIOMotorDatabase, key_id: str) -> bool:
    """Re-activate a revoked or deactivated API key."""
    oid = to_object_id(key_id)
    now = utc_now()
    existing = await db[API_KEYS].find_one({"_id": oid}, {"key_prefix": 1})
    res = await db[API_KEYS].update_one(
        {"_id": oid},
        {"$set": {"is_active": True, "is_revoked": False, "revoked_at": None, "updated_at": now}},
    )
    if res.matched_count == 0:
        raise NotFoundError("API key not found")
    invalidate_api_key_cache(existing.get("key_prefix") if existing else None)
    return True
