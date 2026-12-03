"""Online, throttled backfill script appending `?v=<sha256[:12]>` to stored `/static/` media URLs.

Safe to run against a live production MongoDB while traffic is served:
processes documents in chunks of 500 with brief pauses between batches, never renames
or moves files on disk, and updates `catalog_version` only when rows change.

Usage:
    PYTHONPATH=. .venv/bin/python -m scripts.backfill_media_version_urls --dry-run
    PYTHONPATH=. .venv/bin/python -m scripts.backfill_media_version_urls
"""

import argparse
import asyncio
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pymongo import UpdateOne

from config.paths import ROOT_DIR, STATIC_DIR
from database.collections import (
    ADMIN_USERS,
    APP_INSTANCES,
    ASSETS,
    CATEGORIES,
    INSTANCE_ASSETS,
    INSTANCE_CATEGORIES,
    INSTANCE_SUBCATEGORIES,
    INSTANCE_SUPER_CATEGORIES,
    MANAGERS,
    SUBCATEGORIES,
    SUPER_CATEGORIES,
)
from database.connection import close_database, get_database
from database.materialized import bump_all_instance_catalog_versions
from utils.file_utils import compute_sha256, with_content_version
from utils.perf_cache import invalidate_all_caches

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_COLLECTION_MEDIA_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (APP_INSTANCES, ("app_icon",)),
    (SUPER_CATEGORIES, ("image_url", "thumbnail_url")),
    (CATEGORIES, ("image_url", "thumbnail_url")),
    (SUBCATEGORIES, ("image_url", "thumbnail_url")),
    (ASSETS, ("thumbnail_url", "more_fields")),
    (INSTANCE_SUPER_CATEGORIES, ("image_url", "thumbnail_url", "overrides")),
    (INSTANCE_CATEGORIES, ("image_url", "thumbnail_url", "overrides")),
    (INSTANCE_SUBCATEGORIES, ("image_url", "thumbnail_url", "overrides")),
    (INSTANCE_ASSETS, ("thumbnail_url", "overrides")),
    (MANAGERS, ("avatar_url", "profile_image", "image_url")),
    (ADMIN_USERS, ("avatar_url", "profile_image", "image_url")),
)


def _hash_static_file(url_path: str, hash_cache: dict[Path, str | None], static_root: Path) -> str | None:
    """Compute and memoize `<sha256[:12]>` for a `/static/...` URL path inside `static_root`."""
    rel = url_path.lstrip("/")
    candidate = (ROOT_DIR / rel).resolve()
    try:
        candidate.relative_to(static_root)
    except ValueError:
        return None

    if candidate in hash_cache:
        return hash_cache[candidate]

    if not candidate.exists() or not candidate.is_file():
        hash_cache[candidate] = None
        return None

    digest = compute_sha256(candidate.read_bytes())[:12]
    hash_cache[candidate] = digest
    return digest


def _rewrite_media_value(
    value: Any,
    hash_cache: dict[Path, str | None],
    static_root: Path,
) -> tuple[Any, bool]:
    """Recursively append `?v=<sha256[:12]>` on local `/static/` URLs in nested dicts/lists."""
    if isinstance(value, str):
        parsed = urlsplit(value)
        if not parsed.path.startswith("/static/"):
            return value, False
        digest = _hash_static_file(parsed.path, hash_cache, static_root)
        if not digest:
            return value, False
        updated = with_content_version(value, digest)
        return updated, updated != value

    if isinstance(value, list):
        changed = False
        new_list: list[Any] = []
        for item in value:
            new_item, item_changed = _rewrite_media_value(item, hash_cache, static_root)
            changed = changed or item_changed
            new_list.append(new_item)
        return (new_list, True) if changed else (value, False)

    if isinstance(value, dict):
        changed = False
        new_dict: dict[str, Any] = {}
        for k, v in value.items():
            new_v, v_changed = _rewrite_media_value(v, hash_cache, static_root)
            changed = changed or v_changed
            new_dict[k] = new_v
        return (new_dict, True) if changed else (value, False)

    return value, False


async def backfill_media_version_urls(
    db=None,
    *,
    dry_run: bool = False,
    batch_size: int = 500,
    pause_seconds: float = 0.05,
    static_dir: Path | None = None,
) -> dict[str, Any]:
    """Populate `?v=<sha256[:12]>` across existing `/static/` URLs in MongoDB."""
    should_close = False
    if db is None:
        db = get_database()
        should_close = True

    static_root = (static_dir or STATIC_DIR).resolve()
    hash_cache: dict[Path, str | None] = {}
    counts: dict[str, int] = {}
    total_updated = 0

    try:
        for coll_name, fields in _COLLECTION_MEDIA_FIELDS:
            projection = {"_id": 1, **{field: 1 for field in fields}}
            coll_updated = 0
            last_id = None

            while True:
                query: dict[str, Any] = {"_id": {"$gt": last_id}} if last_id is not None else {}
                docs = await (
                    db[coll_name]
                    .find(query, projection)
                    .sort("_id", 1)
                    .limit(batch_size)
                    .to_list(length=batch_size)
                )
                if not docs:
                    break
                last_id = docs[-1]["_id"]

                ops: list[UpdateOne] = []
                for doc in docs:
                    updates: dict[str, Any] = {}
                    for field in fields:
                        if field not in doc or doc[field] is None:
                            continue
                        new_val, changed = _rewrite_media_value(doc[field], hash_cache, static_root)
                        if changed:
                            updates[field] = new_val
                    if updates:
                        ops.append(UpdateOne({"_id": doc["_id"]}, {"$set": updates}))

                if ops:
                    if not dry_run:
                        await db[coll_name].bulk_write(ops, ordered=False)
                    coll_updated += len(ops)

                if len(docs) < batch_size:
                    break
                if pause_seconds > 0:
                    await asyncio.sleep(pause_seconds)

            counts[coll_name] = coll_updated
            total_updated += coll_updated

        if total_updated > 0 and not dry_run:
            await bump_all_instance_catalog_versions(db)
            invalidate_all_caches()

        logger.info(
            "Media URL version backfill %s: %d documents updated (%s).",
            "dry-run complete" if dry_run else "complete",
            total_updated,
            counts,
        )
        return {"dry_run": dry_run, "total_updated": total_updated, "collections": counts}
    finally:
        if should_close:
            await close_database()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backfill ?v=<sha256[:12]> on stored /static/ URLs.")
    parser.add_argument("--dry-run", action="store_true", help="Compute updates without writing to MongoDB.")
    parser.add_argument("--batch-size", type=int, default=500, help="Documents processed per batch.")
    parser.add_argument("--pause-seconds", type=float, default=0.05, help="Pause between batches.")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    asyncio.run(
        backfill_media_version_urls(
            dry_run=args.dry_run,
            batch_size=args.batch_size,
            pause_seconds=args.pause_seconds,
        )
    )
