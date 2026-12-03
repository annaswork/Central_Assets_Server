"""API endpoint for live notification badge polling."""

import asyncio
import time
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from authorization.admin_session import get_current_admin_session
from authorization.manager_session import get_current_manager_session
from database.collections import ADMIN_USERS, APP_INSTANCE_ACCESS_REQUESTS, MANAGERS, MESSAGES
from database.connection import get_database
from utils.datetimes import utc_now
from utils.ids import to_object_id
from utils.perf_cache import badge_summary_cache

router = APIRouter(prefix="/api/notifications", tags=["Live Notifications"])

# Presence heartbeat window; last_seen_at writes are throttled to once per 30s per user.
ONLINE_WINDOW = timedelta(seconds=90)
_LAST_SEEN_THROTTLE_SECONDS = 30.0
_last_seen_written: dict[str, float] = {}


def _online_filter() -> dict[str, Any]:
    return {"last_seen_at": {"$gte": utc_now() - ONLINE_WINDOW}}


async def _online_ids(db: Any, collection: str) -> list[str]:
    docs = await db[collection].find(_online_filter(), {"_id": 1}).to_list(length=1000)
    return [str(d["_id"]) for d in docs]


async def _touch_last_seen(db: Any, collection: str, user_id: str) -> None:
    now_mono = time.monotonic()
    key = f"{collection}:{user_id}"
    if now_mono - _last_seen_written.get(key, 0.0) < _LAST_SEEN_THROTTLE_SECONDS:
        return
    _last_seen_written[key] = now_mono
    await db[collection].update_one({"_id": to_object_id(user_id)}, {"$set": {"last_seen_at": utc_now()}})


@router.get("/badge-counts")
async def get_badge_counts(request: Request, portal: str | None = None) -> JSONResponse:
    """Return unread message and pending request counts for live polling."""
    db = get_database()

    # 1. Admin session
    admin_session = get_current_admin_session(request) if portal != "manager" else None
    if admin_session:
        try:
            admin_id = admin_session.get("user_id")
            if admin_id:
                await _touch_last_seen(db, ADMIN_USERS, admin_id)

            cache_key = ("poll", "admin", admin_id or "")
            cached = badge_summary_cache.get(cache_key)
            if cached is not None:
                return JSONResponse(cached)

            async def _mgr_unread() -> int:
                unread_manager_ids = await db[MESSAGES].distinct(
                    "manager_id",
                    {"sender_role": "manager", "status": "unread", "channel_type": {"$ne": "admin_direct"}},
                )
                if not unread_manager_ids:
                    return 0
                valid_ids = [to_object_id(mid) for mid in unread_manager_ids if mid]
                return await db[MANAGERS].count_documents({"_id": {"$in": valid_ids}})

            async def _team_unread() -> int:
                if not admin_id:
                    return 0
                admin_oid = to_object_id(admin_id)
                unread_admin_sender_ids = await db[MESSAGES].distinct(
                    "sender_id",
                    {
                        "channel_type": "admin_direct",
                        "recipient_id": {"$in": [admin_oid, str(admin_oid)]},
                        "status": "unread",
                    },
                )
                return len(unread_admin_sender_ids)

            unread_mgr_count, unread_team_count, pending_count, mgr_online, admin_online = await asyncio.gather(
                _mgr_unread(),
                _team_unread(),
                db[APP_INSTANCE_ACCESS_REQUESTS].count_documents({"status": "pending"}),
                _online_ids(db, MANAGERS),
                _online_ids(db, ADMIN_USERS),
            )
            payload = {
                "role": "admin",
                "unread_messages": unread_mgr_count + unread_team_count,
                "unread_manager_messages": unread_mgr_count,
                "unread_team_messages": unread_team_count,
                "pending_requests": pending_count,
                "online_ids": mgr_online + admin_online,
            }
            badge_summary_cache.set(cache_key, payload, ttl=8.0)
            return JSONResponse(payload)
        except Exception:
            return JSONResponse({
                "role": "admin",
                "unread_messages": 0,
                "pending_requests": 0,
            })

    # 2. Manager session
    manager_session = get_current_manager_session(request) if portal != "admin" else None
    if manager_session and "user_id" in manager_session:
        try:
            m_id = manager_session["user_id"]
            m_oid = to_object_id(m_id)
            await _touch_last_seen(db, MANAGERS, m_id)

            cache_key = ("poll", "manager", str(m_id))
            cached = badge_summary_cache.get(cache_key)
            if cached is not None:
                return JSONResponse(cached)

            has_unread, admin_online = await asyncio.gather(
                db[MESSAGES].count_documents(
                    {
                        "$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}],
                        "sender_role": "admin",
                        "status": "unread",
                    },
                    limit=1,
                ),
                db[ADMIN_USERS].count_documents(_online_filter(), limit=1),
            )
            payload = {
                "role": "manager",
                "unread_messages": 1 if has_unread > 0 else 0,
                "pending_requests": 0,
                "online_ids": ["admin"] if admin_online else [],
            }
            badge_summary_cache.set(cache_key, payload, ttl=8.0)
            return JSONResponse(payload)
        except Exception:
            return JSONResponse({
                "role": "manager",
                "unread_messages": 0,
                "pending_requests": 0,
            })

    return JSONResponse({
        "role": "guest",
        "unread_messages": 0,
        "pending_requests": 0,
    })
