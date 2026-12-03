"""Authorization middleware inspecting X-API-Key on /api/v1 routes and protected static media."""

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from authorization.admin_session import get_current_admin_session
from authorization.api_key import verify_api_key
from authorization.encryption import verify_media_signature
from authorization.manager_session import get_current_manager_session
from config.constants import ALL_SCOPES
from controller.manager_controller import manager_can_access_static_media_path
from database.connection import get_database
from utils.errors import UnauthorizedError
from utils.responses import error_response

PUBLIC_PATHS = {"/health", "/ready", "/docs", "/redoc", "/openapi.json"}


def extract_api_key(request: Request) -> str | None:
    """Extract raw API key from headers or query parameters.

    Supported channels:
    1. Custom Header: X-API-Key / x-api-key
    2. Query Parameter: api_key, apiKey, or key (enables Chrome address bar & <img> tag access)
    3. Authorization Header: Bearer <key> or ApiKey <key>
    """
    # 1. Custom Header: X-API-Key
    key = request.headers.get("X-API-Key") or request.headers.get("x-api-key")
    if key and key.strip():
        return key.strip()

    # 2. Query Parameter: api_key, apiKey, key
    query_key = (
        request.query_params.get("api_key")
        or request.query_params.get("apiKey")
        or request.query_params.get("key")
    )
    if query_key and query_key.strip():
        return query_key.strip()

    # 3. Standard Authorization Header
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.strip():
        parts = auth_header.strip().split()
        if len(parts) == 2 and parts[0].lower() in ("bearer", "apikey"):
            return parts[1]
        elif len(parts) == 1 and parts[0].startswith("ak_"):
            return parts[0]

    return None


def is_public_static_path(path: str) -> bool:
    """Determine whether a /static path is a public asset (default fallback icon, app icons, avatars).

    All central library assets in /static/central_data/ (thumbnails, images, videos, audios,
    animations, documents, frames, HTML widgets) require an API key or an active dashboard session.
    """
    clean_path = path.split("?")[0].rstrip("/")
    if not clean_path.startswith("/static"):
        return True

    # Root /static or fallback placeholder icon
    if clean_path in ("/static", "/static/") or clean_path.endswith("/thumbnail_default.png"):
        return True

    # User profile avatars and app instance icons are public
    if clean_path.startswith(("/static/profiles/", "/static/app_data/")):
        return True

    # Everything else under /static (including ALL /static/central_data/ assets) is strictly protected
    return False


class AuthorizationMiddleware:
    """Pure ASGI authorization middleware for /static and /api/v1."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        # Fast-path skip for admin/manager/health/docs/admin-assets routes
        if not path.startswith("/static") and (not path.startswith("/api/v1") or path in PUBLIC_PATHS):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)

        # 1. Static media protection (/static/...)
        if path.startswith("/static"):
            if is_public_static_path(path):
                await self.app(scope, receive, send)
                return

            # Check stateless HMAC-signed CDN/edge media URL (?exp=&sig=) before session/API-key checks
            sig_param = request.query_params.get("sig")
            exp_param = request.query_params.get("exp")
            if sig_param is not None or exp_param is not None:
                is_valid_sig, remaining_ttl = verify_media_signature(path, exp_param, sig_param)
                if not is_valid_sig:
                    resp = JSONResponse(
                        status_code=401,
                        content=error_response(
                            "INVALID_MEDIA_SIGNATURE",
                            "Media URL signature is invalid or expired",
                        ),
                    )
                    await resp(scope, receive, send)
                    return
                request.state.media_signed_url = True
                request.state.media_signed_ttl = remaining_ttl
                await self.app(scope, receive, send)
                return

            # Allow active Admin or Manager dashboard sessions to view media
            admin_session = get_current_admin_session(request)
            if admin_session:
                await self.app(scope, receive, send)
                return

            manager_session = get_current_manager_session(request)
            if manager_session:
                db = get_database()
                allowed = await manager_can_access_static_media_path(
                    db, manager_session["user_id"], path
                )
                if not allowed:
                    resp = JSONResponse(
                        status_code=403,
                        content=error_response(
                            "FORBIDDEN",
                            "Central Data access is restricted for your account by an Administrator.",
                        ),
                    )
                    await resp(scope, receive, send)
                    return
                await self.app(scope, receive, send)
                return

            # Protected media requires API key via X-API-Key header, query param (?api_key=...), or Authorization header
            raw_key = extract_api_key(request)
            if not raw_key:
                resp = JSONResponse(
                    status_code=401,
                    content=error_response(
                        "MISSING_API_KEY",
                        "API key is required to access protected media files",
                    ),
                )
                await resp(scope, receive, send)
                return

            try:
                db = get_database()
                key_in_db = await verify_api_key(db, raw_key)
                request.state.api_key = key_in_db
                await self.app(scope, receive, send)
                return
            except UnauthorizedError as err:
                resp = JSONResponse(
                    status_code=401,
                    content=error_response(err.code, err.message, err.details),
                )
                await resp(scope, receive, send)
                return
            except Exception as exc:
                resp = JSONResponse(
                    status_code=401,
                    content=error_response("INVALID_API_KEY", str(exc)),
                )
                await resp(scope, receive, send)
                return

        # 2. Allow OpenAPI JSON documentation on API paths
        if path.endswith("/openapi.json"):
            await self.app(scope, receive, send)
            return

        raw_key = extract_api_key(request)
        if not raw_key:
            # Allow authenticated admin web sessions to access API endpoints
            admin_session = get_current_admin_session(request)
            if admin_session:
                request.state.api_key = {
                    "id": "session_admin",
                    "key_prefix": "session_admin",
                    "name": admin_session.get("username", "admin"),
                    "app_instance_id": None,
                    "scopes": list(ALL_SCOPES),
                    "rate_limit_per_min": 10000,
                    "app_surge_ceiling_per_min": 50000,
                }
                await self.app(scope, receive, send)
                return

            resp = JSONResponse(
                status_code=401,
                content=error_response(
                    "MISSING_API_KEY",
                    "API key is required",
                ),
            )
            await resp(scope, receive, send)
            return

        try:
            db = get_database()
            key_in_db = await verify_api_key(db, raw_key)
            request.state.api_key = key_in_db
        except UnauthorizedError as err:
            resp = JSONResponse(
                status_code=401,
                content=error_response(err.code, err.message, err.details),
            )
            await resp(scope, receive, send)
            return
        except Exception as exc:
            resp = JSONResponse(
                status_code=401,
                content=error_response("INVALID_API_KEY", str(exc)),
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)
