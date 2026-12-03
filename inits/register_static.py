"""Mounts static file directories for media and admin assets."""

import re
from urllib.parse import parse_qs

from fastapi import FastAPI
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

from config.paths import (
    STATIC_DIR,
    TEMPLATE_CSS_DIR,
    TEMPLATE_JS_DIR,
    ensure_directories_exist,
)
from config.settings import settings
from middlewares.authorization_middleware import is_public_static_path


# Uploads stored as "<sha256[:16]>_<name>" never change at that URL; others can carry ?v=<hash>
_CONTENT_ADDRESSED = re.compile(r"(^|/)[0-9a-f]{16}_[^/]+$")
_VERSION_QUERY_RE = re.compile(r"^[0-9a-f]{8,64}$", re.IGNORECASE)
_SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data: https:; font-src data:"


def _has_version_token(path: str, scope: dict) -> bool:
    """Return True if filename is content-addressed or request carries a valid `?v=` hash."""
    if _CONTENT_ADDRESSED.search(path):
        return True
    raw_qs = scope.get("query_string") or b""
    if not raw_qs:
        return False
    parsed = parse_qs(raw_qs.decode("latin-1"))
    return any(_VERSION_QUERY_RE.match(val) for val in parsed.get("v", []))


def _apply_media_headers(resp: Response, path: str, scope: dict) -> None:
    """Apply Cache-Control, Vary, and SVG security headers consistently."""
    scope_path = scope.get("path") or f"/static/{path.lstrip('/')}"
    state = scope.get("state") or {}

    if state.get("media_signed_url"):
        ttl = max(0, int(state.get("media_signed_ttl") or 0))
        resp.headers["Cache-Control"] = f"public, max-age={ttl}, s-maxage={ttl}, immutable"
    else:
        is_public = is_public_static_path(scope_path)
        is_versioned = _has_version_token(path, scope)
        if is_public:
            resp.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable"
                if is_versioned
                else "public, max-age=3600, must-revalidate"
            )
        else:
            resp.headers["Cache-Control"] = (
                "private, max-age=31536000, immutable" if is_versioned else "private, no-cache"
            )
            resp.headers["Vary"] = "Cookie, X-API-Key, Authorization"

    if path.lower().endswith(".svg"):
        resp.headers["Content-Security-Policy"] = _SVG_CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"


class MediaFiles(StaticFiles):
    """Media with immutable/signed CDN cache policies and an SVG sandbox CSP."""

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        if settings.USE_X_ACCEL_REDIRECT:
            clean = path.lstrip("/")
            resp = Response(status_code=200)
            resp.headers["X-Accel-Redirect"] = f"{settings.X_ACCEL_PREFIX.rstrip('/')}/{clean}"
            _apply_media_headers(resp, path, scope)
            return resp

        response = await super().get_response(path, scope)
        _apply_media_headers(response, path, scope)
        return response


class RevalidatedFiles(StaticFiles):
    """Admin css/js: browsers keep their copy but revalidate it (cheap 304), so edits show up on next load."""

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def register_static_routes(app: FastAPI) -> None:
    """Mount /static for user-uploaded media and /admin-assets for templates css/js."""
    ensure_directories_exist()

    app.mount("/static", MediaFiles(directory=str(STATIC_DIR)), name="static")
    app.mount("/admin-assets/css", RevalidatedFiles(directory=str(TEMPLATE_CSS_DIR)), name="admin_css")
    app.mount("/admin-assets/js", RevalidatedFiles(directory=str(TEMPLATE_JS_DIR)), name="admin_js")
