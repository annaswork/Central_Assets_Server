"""Registers request middlewares in strict canonical order."""

from fastapi import FastAPI
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from middlewares.analytics_middleware import AnalyticsMiddleware
from middlewares.authorization_middleware import AuthorizationMiddleware
from middlewares.cors_middleware import setup_cors_middleware
from middlewares.error_middleware import ErrorMiddleware
from middlewares.notifications_middleware import NotificationsMiddleware
from middlewares.rate_limit_middleware import RateLimitMiddleware
from middlewares.request_id_middleware import RequestIdMiddleware

# Pre-compressed / binary media formats gain nothing from GZip and waste CPU / break edge range caching
_NON_COMPRESSIBLE_MEDIA_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".avif",
    ".apng",
    ".mp4",
    ".webm",
    ".mov",
    ".avi",
    ".mkv",
    ".mp3",
    ".wav",
    ".ogg",
    ".aac",
    ".m4a",
    ".pdf",
    ".zip",
    ".woff",
    ".woff2",
)


class _MediaSafeGZipMiddleware:
    """Apply GZip compression while bypassing already-compressed `/static/` binary media."""

    def __init__(self, app: ASGIApp, minimum_size: int = 1024) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = (scope.get("path") or "").lower()
            if path.startswith("/static/") and path.endswith(_NON_COMPRESSIBLE_MEDIA_EXTS):
                await self.app(scope, receive, send)
                return
        await self.gzip(scope, receive, send)


def register_middlewares(app: FastAPI) -> None:
    """Add application middlewares in the fixed canonical execution order."""
    app.add_middleware(ErrorMiddleware)
    app.add_middleware(NotificationsMiddleware)
    app.add_middleware(AuthorizationMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(AnalyticsMiddleware)
    setup_cors_middleware(app)
    app.add_middleware(RequestIdMiddleware)
    # Outermost: compresses HTML/JSON/JS/SVG while bypassing binary images/video/audio
    app.add_middleware(_MediaSafeGZipMiddleware, minimum_size=1024)
