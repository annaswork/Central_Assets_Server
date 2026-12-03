"""Middleware for populating unread message and pending request counts on request.state."""

import asyncio
from typing import Any

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from authorization.admin_session import get_current_admin_session
from authorization.manager_session import get_current_manager_session
from database.collections import ADMIN_USERS, APP_INSTANCE_ACCESS_REQUESTS, MANAGERS, MESSAGES
from database.connection import get_database
from utils.ids import to_object_id
from utils.perf_cache import badge_summary_cache, user_profile_cache


def _is_html_navigation(request: Request, path: str) -> bool:
    """Only run portal badge/user queries for HTML GET navigations, never AJAX/JSON/POST actions."""
    if request.method not in ("GET", "HEAD"):
        return False
    if path.startswith(("/admin/api/", "/manager/api/", "/admin-assets/", "/static/")):
        return False
    if path.endswith(("/login", "/logout", "/register")) or "/picker/" in path:
        return False
    if request.headers.get("x-requested-with", "").lower() == "xmlhttprequest":
        return False
    accept = request.headers.get("accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return False
    return True


async def _load_admin_badges(db: Any, admin_id: str | None) -> dict[str, int]:
    cache_key = ("mw", "admin", admin_id or "")
    cached = badge_summary_cache.get(cache_key)
    if cached is not None:
        return cached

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

    unread_mgr, unread_team, pending_count = await asyncio.gather(
        _mgr_unread(),
        _team_unread(),
        db[APP_INSTANCE_ACCESS_REQUESTS].count_documents({"status": "pending"}),
    )
    summary = {
        "total_unread": unread_mgr + unread_team,
        "unread_mgr": unread_mgr,
        "unread_team": unread_team,
        "pending_count": pending_count,
    }
    badge_summary_cache.set(cache_key, summary, ttl=10.0)
    return summary


async def _load_admin_user_profile(db: Any, admin_id: str) -> dict[str, Any] | None:
    cache_key = ("admin", str(admin_id))
    cached = user_profile_cache.get(cache_key)
    if cached is not None:
        return cached
    admin_user = await db[ADMIN_USERS].find_one(
        {"_id": to_object_id(admin_id)},
        {"username": 1, "full_name": 1, "display_name": 1, "profile_picture": 1},
    )
    if not admin_user:
        return None
    name = admin_user.get("full_name") or admin_user.get("display_name") or (
        (admin_user.get("username") or "Admin").capitalize()
    )
    profile = {
        "id": str(admin_user["_id"]),
        "username": admin_user.get("username"),
        "name": name,
        "profile_picture": admin_user.get("profile_picture"),
        "role": "admin",
        "initial": (name or "A")[:1].upper(),
    }
    user_profile_cache.set(cache_key, profile, ttl=30.0)
    return profile


async def _load_manager_user_profile(db: Any, manager_id: str) -> dict[str, Any] | None:
    cache_key = ("manager", str(manager_id))
    cached = user_profile_cache.get(cache_key)
    if cached is not None:
        return cached
    m_oid = to_object_id(manager_id)
    manager_user = await db[MANAGERS].find_one(
        {"_id": m_oid},
        {"username": 1, "display_name": 1, "full_name": 1, "profile_picture": 1, "can_access_central_data": 1},
    )
    if not manager_user:
        return None
    name = manager_user.get("display_name") or manager_user.get("full_name") or (
        (manager_user.get("username") or "Manager").capitalize()
    )
    profile = {
        "id": str(manager_user["_id"]),
        "username": manager_user.get("username"),
        "name": name,
        "profile_picture": manager_user.get("profile_picture"),
        "role": "manager",
        "initial": (name or "M")[:1].upper(),
        "can_access_central_data": bool(manager_user.get("can_access_central_data", True)),
    }
    user_profile_cache.set(cache_key, profile, ttl=30.0)
    return profile


class NotificationsMiddleware:
    """Pure ASGI middleware populating cached sidebar badges & user profile for portal HTML pages."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        state["admin_unread_messages_count"] = 0
        state["admin_pending_requests_count"] = 0
        state["manager_unread_messages_count"] = 0
        state["current_user"] = None

        path = scope.get("path", "")
        if not path.startswith(("/admin", "/manager")):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        if not _is_html_navigation(request, path):
            await self.app(scope, receive, send)
            return

        if path.startswith("/admin"):
            admin_session = get_current_admin_session(request)
            if admin_session:
                try:
                    db = get_database()
                    admin_id = admin_session.get("user_id")
                    if admin_id:
                        summary, profile = await asyncio.gather(
                            _load_admin_badges(db, admin_id),
                            _load_admin_user_profile(db, admin_id),
                        )
                    else:
                        summary = await _load_admin_badges(db, None)
                        profile = None
                    state["admin_unread_messages_count"] = summary["total_unread"]
                    state["admin_unread_manager_count"] = summary["unread_mgr"]
                    state["admin_unread_team_count"] = summary["unread_team"]
                    state["admin_pending_requests_count"] = summary["pending_count"]
                    state["current_user"] = profile
                except Exception:
                    pass
        elif path.startswith("/manager"):
            manager_session = get_current_manager_session(request)
            if manager_session and "user_id" in manager_session:
                try:
                    db = get_database()
                    m_id = manager_session["user_id"]
                    m_oid = to_object_id(m_id)
                    badge_key = ("mw", "manager", str(m_id))
                    cached_unread = badge_summary_cache.get(badge_key)

                    async def _mgr_has_unread() -> int:
                        if cached_unread is not None:
                            return int(cached_unread)
                        cnt = await db[MESSAGES].count_documents(
                            {
                                "$or": [{"manager_id": m_oid}, {"manager_id": str(m_oid)}],
                                "sender_role": "admin",
                                "status": "unread",
                            },
                            limit=1,
                        )
                        val = 1 if cnt > 0 else 0
                        badge_summary_cache.set(badge_key, val, ttl=10.0)
                        return val

                    unread_flag, profile = await asyncio.gather(
                        _mgr_has_unread(),
                        _load_manager_user_profile(db, m_id),
                    )
                    state["manager_unread_messages_count"] = unread_flag
                    state["current_user"] = profile
                except Exception:
                    pass

        await self.app(scope, receive, send)
