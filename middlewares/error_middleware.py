"""Global exception catching and JSON error response envelope formatter."""

import logging

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from utils.errors import AppError
from utils.responses import error_response

logger = logging.getLogger(__name__)


class ErrorMiddleware:
    """Pure ASGI global exception handler preserving standard JSON error envelopes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_wrapper(message: dict) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except AppError as app_err:
            if response_started:
                raise
            path = scope.get("path", "")
            logger.warning(
                f"Application domain error: {app_err.code} - {app_err.message} (path: {path})"
            )
            resp = JSONResponse(
                status_code=app_err.status_code,
                content=error_response(app_err.code, app_err.message, app_err.details),
            )
            await resp(scope, receive, send)
        except Exception as exc:
            if response_started:
                raise
            path = scope.get("path", "")
            logger.error(f"Unhandled server error on {path}: {exc}", exc_info=True)
            resp = JSONResponse(
                status_code=500,
                content=error_response(
                    "INTERNAL_SERVER_ERROR",
                    "An unexpected error occurred. Please try again later.",
                ),
            )
            await resp(scope, receive, send)
