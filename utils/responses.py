"""Standard API response envelopes."""

from collections.abc import Sequence
from typing import Any, TypeVar

from bson import ObjectId
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

T = TypeVar("T")


def page_response(
    items: Sequence[Any],
    total: int,
    page: int,
    page_size: int,
    has_next_override: bool | None = None,
) -> dict[str, Any]:
    """Builds the canonical paginated list response envelope."""
    has_next = has_next_override if has_next_override is not None else ((page * page_size) < total)
    return {
        "items": list(items),
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": has_next,
    }


def instance_paginated_response(
    page_data: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Return the paginated items array with X-* pagination metadata headers."""
    items = page_data.get("items", [])
    total = int(page_data.get("total", 0))
    page = int(page_data.get("page", 1))
    page_size = int(page_data.get("page_size", 20))
    has_next = bool(page_data.get("has_next", False))

    headers = {
        "X-Total-Count": str(total),
        "X-Page": str(page),
        "X-Page-Size": str(page_size),
        "X-Has-Next": "true" if has_next else "false",
    }
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        content=jsonable_encoder(items, custom_encoder={ObjectId: str}),
        headers=headers,
    )


def error_response(
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Builds the canonical error response envelope."""
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
        }
    }


def bulk_item_result(
    index: int,
    status: str,
    id: str | None = None,
    error: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Constructs a single item outcome for a bulk response."""
    result: dict[str, Any] = {
        "index": index,
        "status": status,  # "created", "skipped", "failed"
    }
    if id:
        result["id"] = str(id)
    if error:
        result["error"] = error
    if details:
        result["details"] = details
    return result


def bulk_response(
    results: list[dict[str, Any]],
    atomic: bool = False,
) -> dict[str, Any]:
    """Builds the 207 Multi-Status summary envelope for bulk operations."""
    total = len(results)
    created_count = sum(1 for r in results if r.get("status") == "created")
    skipped_count = sum(1 for r in results if r.get("status") == "skipped")
    failed_count = sum(1 for r in results if r.get("status") == "failed")

    return {
        "items": results,
        "total": total,
        "created": created_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "atomic": atomic,
    }


def safe_redirect_url(
    url: str | None,
    default: str = "/admin",
    allowed_prefix: str = "/admin/",
) -> str:
    """Ensures redirect target is a safe internal URL starting with allowed prefix."""
    if not url:
        return default
    clean = url.strip()
    if (clean == allowed_prefix.rstrip("/") or clean.startswith(allowed_prefix)) and not clean.startswith("//"):
        return clean
    return default


def append_query_params(base_url: str, params: dict[str, Any]) -> str:
    """Appends or updates query parameters in a given URL string safely."""
    from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

    parsed = urlparse(base_url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    for k, v in params.items():
        if v is not None:
            qs[k] = [str(v)]
    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))
