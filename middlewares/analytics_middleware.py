"""Analytics middleware measuring handler timing and enqueueing events for monitored route templates."""

import time
from dataclasses import dataclass

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from analytics.allowed_paths import is_monitored
from analytics.event_builder import build_analytics_event
from analytics.recorder import enqueue_analytics_event


@dataclass
class _ResponseMeta:
    status_code: int
    headers: Headers


class AnalyticsMiddleware:
    """Pure ASGI analytics middleware."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Fast-skip non-API paths before doing any route/timer work beyond basic perf_counter
        raw_path = scope.get("path", "")
        if not raw_path.startswith("/api/"):
            await self.app(scope, receive, send)
            return

        start_time = time.perf_counter()
        status_code = 500
        resp_headers = Headers()
        error_code: str | None = None
        error_reason: str | None = None

        async def send_wrapper(message: dict) -> None:
            nonlocal status_code, resp_headers
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                resp_headers = Headers(raw=message.get("headers", []))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            error_code = type(exc).__name__
            error_reason = str(exc)
            raise
        finally:
            duration_ms = (time.perf_counter() - start_time) * 1000.0
            route = scope.get("route")
            path_template = route.path if route and hasattr(route, "path") else raw_path
            is_error = status_code >= 400 or error_code is not None
            is_api_path = path_template.startswith("/api/")

            should_record = False
            if is_api_path:
                if is_error:
                    should_record = True
                else:
                    rule = await is_monitored(scope.get("method", "GET"), path_template)
                    if rule:
                        should_record = True

            if should_record:
                request = Request(scope, receive=receive)
                event = build_analytics_event(
                    request=request,
                    response=_ResponseMeta(status_code=status_code, headers=resp_headers),  # type: ignore[arg-type]
                    path_template=path_template,
                    duration_ms=duration_ms,
                    error_code=error_code,
                    error_reason=error_reason,
                )
                enqueue_analytics_event(event)
