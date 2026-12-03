"""Asset media-type detection rules shared between MongoDB filters, in-memory filters, and materialized indexes."""

import re
from typing import Any

ASSET_TYPE_RULES: dict[str, dict[str, Any]] = {
    "image": {
        "aliases": ("image", "images"),
        "own": ("image", "image_list"),
        "key": r"image|img|photo|pic",
        "url": r"\.(png|jpe?g|webp|gif|svg|bmp|ico|tiff|avif|apng|heic)(\?|$)",
        "mime": r"^image/",
    },
    "video": {
        "aliases": ("video", "videos"),
        "own": ("video", "video_list"),
        "key": r"video|vid|movie",
        "url": r"\.(mp4|webm|mov|mkv|avi|flv|wmv|m4v)(\?|$)",
        "mime": r"^video/",
    },
    "audio": {
        "aliases": ("audio", "audios", "sound"),
        "own": ("audio", "audio_list"),
        "key": r"audio|sound|voice|music",
        "url": r"\.(mp3|wav|aac|m4a|ogg|flac|opus|wma)(\?|$)",
        "mime": r"^audio/",
    },
    "json": {
        "aliases": ("json", "json_data"),
        "own": ("json", "json_data"),
        "key": r"json",
        "url": r"\.json(\?|$)",
        "mime": r"application/json",
    },
    "frames": {
        "aliases": ("frame", "frames"),
        "own": ("frames",),
        "key": r"frame",
        "url": r"frame",
        "mime": r"frame",
    },
    "html": {
        "aliases": ("html", "htm", "web"),
        "own": ("html", "html_list"),
        "key": r"html|htm|web",
        "url": r"\.(html?|htm)(\?|$)",
        "mime": r"^text/html",
    },
    "file": {
        "aliases": ("file", "files", "document", "documents", "xml", "doc", "pdf"),
        "own": ("file", "file_list"),
        "key": r"file|doc|document|xml|pdf|sheet|attachment",
        "url": r"\.(xml|pdf|docx?|xlsx?|txt|csv|zip|rar|7z|tar|gz)(\?|$)",
        "mime": r"^(application/(xml|pdf|msword|vnd\.|zip|x-)|text/(plain|csv|xml))",
    },
}

_ALL_BLOCK_TYPES = {t for rule in ASSET_TYPE_RULES.values() for t in rule["own"]}


def _resolve_asset_type(asset_type: str | None) -> tuple[str, dict[str, Any], list[str]] | None:
    """Map a user-supplied type alias to (canonical name, rule, excluded block types)."""
    dt = (asset_type or "").lower().strip()
    for name, rule in ASSET_TYPE_RULES.items():
        if dt in rule["aliases"]:
            return name, rule, sorted(_ALL_BLOCK_TYPES - set(rule["own"]))
    return None


def canonical_asset_type_name(asset_type: str | None) -> str | None:
    """Return canonical type key (e.g. 'images' -> 'image') or None if unrecognized."""
    resolved = _resolve_asset_type(asset_type)
    return resolved[0] if resolved else None


def build_asset_type_filter(asset_type: str | None) -> dict[str, Any] | None:
    """Build a MongoDB query condition matching assets whose more_fields contain the given type."""
    resolved = _resolve_asset_type(asset_type)
    if not resolved:
        return None
    name, rule, excluded_types = resolved
    key_re, url_re, mime_re = rule["key"], rule["url"], rule["mime"]

    def media_match(var: str) -> dict[str, Any]:
        return {
            "$or": [
                {"$regexMatch": {"input": {"$ifNull": [f"{var}.mime", ""]}, "regex": mime_re, "options": "i"}},
                {"$regexMatch": {"input": {"$ifNull": [f"{var}.url", ""]}, "regex": url_re, "options": "i"}},
            ]
        }

    def any_item_matches(input_expr: str) -> dict[str, Any]:
        return {
            "$anyElementTrue": {
                "$map": {
                    "input": input_expr,
                    "as": "subitem",
                    "in": {
                        "$cond": {
                            "if": {"$eq": [{"$type": "$$subitem"}, "object"]},
                            "then": media_match("$$subitem"),
                            "else": False,
                        }
                    },
                }
            }
        }

    type_expr: dict[str, Any] = {
        "$expr": {
            "$anyElementTrue": {
                "$map": {
                    "input": {"$objectToArray": {"$ifNull": ["$more_fields", {}]}},
                    "as": "item",
                    "in": {
                        "$or": [
                            {"$regexMatch": {"input": "$$item.k", "regex": key_re, "options": "i"}},
                            {
                                "$cond": {
                                    "if": {"$eq": [{"$type": "$$item.v"}, "object"]},
                                    "then": {
                                        "$or": [
                                            {"$regexMatch": {"input": {"$ifNull": ["$$item.v.type", ""]}, "regex": key_re, "options": "i"}},
                                            (
                                                {
                                                    "$or": [
                                                        {"$gt": [{"$size": {"$ifNull": ["$$item.v.coordinates", []]}}, 0]},
                                                        {"$gt": [{"$size": {"$ifNull": ["$$item.v.placeholders", []]}}, 0]},
                                                    ]
                                                }
                                                if name == "frames"
                                                else False
                                            ),
                                            ({"$eq": [{"$type": "$$item.v.data"}, "object"]} if name == "json" else False),
                                            {
                                                "$and": [
                                                    {"$not": [{"$in": [{"$ifNull": ["$$item.v.type", ""]}, excluded_types]}]},
                                                    media_match("$$item.v"),
                                                ]
                                            },
                                            {
                                                "$cond": {
                                                    "if": {"$eq": [{"$type": "$$item.v.items"}, "array"]},
                                                    "then": any_item_matches("$$item.v.items"),
                                                    "else": False,
                                                }
                                            },
                                        ]
                                    },
                                    "else": False,
                                }
                            },
                            {
                                "$cond": {
                                    "if": {"$eq": [{"$type": "$$item.v"}, "array"]},
                                    "then": any_item_matches("$$item.v"),
                                    "else": False,
                                }
                            },
                        ]
                    },
                }
            }
        }
    }

    if name == "audio":
        return {"$or": [type_expr, {"thumbnail_url": {"$regex": url_re, "$options": "i"}}]}
    return type_expr


def asset_has_type(
    more_fields: dict[str, Any] | None,
    asset_type: str,
    thumbnail_url: str | None = None,
) -> bool:
    """In-memory twin of build_asset_type_filter: does this asset contain the given type?"""
    if not asset_type:
        return True
    resolved = _resolve_asset_type(asset_type)
    if not resolved:
        return False
    name, rule, excluded_types = resolved
    more_fields = more_fields if isinstance(more_fields, dict) else {}

    def media_match(item: Any) -> bool:
        return isinstance(item, dict) and bool(
            re.search(rule["mime"], str(item.get("mime") or ""), re.I)
            or re.search(rule["url"], str(item.get("url") or ""), re.I)
        )

    if name == "audio" and thumbnail_url and re.search(rule["url"], thumbnail_url, re.I):
        return True

    for block_key, block_val in more_fields.items():
        if re.search(rule["key"], str(block_key), re.I):
            return True
        if isinstance(block_val, dict):
            b_type = str(block_val.get("type") or "").lower()
            if re.search(rule["key"], b_type, re.I):
                return True
            if name == "frames" and (block_val.get("coordinates") or block_val.get("placeholders")):
                return True
            if name == "json" and isinstance(block_val.get("data"), dict):
                return True
            if b_type not in excluded_types and media_match(block_val):
                return True
            if any(media_match(it) for it in block_val.get("items") or []):
                return True
        elif isinstance(block_val, list) and any(media_match(it) for it in block_val):
            return True

    return False


def compute_asset_types(
    more_fields: dict[str, Any] | None,
    thumbnail_url: str | None = None,
) -> list[str]:
    """Return sorted list of canonical type names present in an asset for indexed filtering."""
    return [name for name in ASSET_TYPE_RULES if asset_has_type(more_fields, name, thumbnail_url)]
