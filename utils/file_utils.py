"""File utilities for magic-byte sniffing, content hashing, and path sanitization."""

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def compute_sha256(content: bytes) -> str:
    """Compute SHA-256 hex digest of file contents for deduplication."""
    return hashlib.sha256(content).hexdigest()


def with_content_version(url: str, content_or_hash: bytes | str) -> str:
    """Append or update `?v=<sha256[:12]>` on local `/static/` URLs without modifying disk paths."""
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.path.startswith("/static/"):
        return url
    digest = compute_sha256(content_or_hash)[:12] if isinstance(content_or_hash, bytes) else str(content_or_hash).strip()[:12]
    if not digest:
        return url
    query_items = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "v"]
    query_items.append(("v", digest))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_items), parts.fragment))


def sanitize_filename(filename: str) -> str:
    """Strip dangerous characters and ensure safe alphanumeric filename."""
    name = Path(filename).name
    # Keep only alphanumeric, dots, underscores, and dashes
    sanitized = re.sub(r"[^a-zA-Z0-9._-]", "_", name)
    return sanitized.strip("._") or "file"


# Anything that can run script or pull in non-image content. href/src may only point at #fragments,
# embedded raster data, or http(s) images; that also blocks entity-obfuscated javascript: URLs.
_SVG_UNSAFE = re.compile(
    rb"<script|<foreignobject|<iframe|<embed|<object|<!entity|javascript:|\son[a-z]+\s*="
    rb"|(?:href|src)\s*=\s*[\"']\s*(?!#|data:image/(?:png|jpe?g|gif|webp);|https?://)"
    rb"|<(?:set|animate)\b[^>]*attributename\s*=\s*[\"']?(?:xlink:)?href",
    re.IGNORECASE,
)


def is_safe_svg(content: bytes) -> bool:
    """True for a UTF-8 SVG without scripts, event handlers, embedded HTML or non-image links.

    ponytail: regex screen, not a full XML sanitizer. The CSP header on served .svg files
    (inits/register_static.py) is the backstop; swap in a real sanitizer if users need complex SVGs.
    """
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return b"<svg" in content.lower() and not _SVG_UNSAFE.search(content)


def sniff_mime_type(content: bytes, filename: str = "") -> str:
    """Sniff MIME type from initial magic bytes, falling back to extension."""
    if len(content) >= 8:
        # PNG: \x89PNG\r\n\x1a\n
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        # JPEG: \xff\xd8\xff
        if content.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        # GIF: GIF87a or GIF89a
        if content.startswith(b"GIF87a") or content.startswith(b"GIF89a"):
            return "image/gif"
        # WEBP: RIFF....WEBP
        if content.startswith(b"RIFF") and len(content) >= 12 and content[8:12] == b"WEBP":
            return "image/webp"
        # MP3: ID3 or sync frame 0xFF\xFB / 0xFF\xF3 / 0xFF\xF2
        if content.startswith(b"ID3") or (content[0] == 0xFF and (content[1] & 0xE0) == 0xE0):
            return "audio/mpeg"
        # WAV: RIFF....WAVE
        if content.startswith(b"RIFF") and len(content) >= 12 and content[8:12] == b"WAVE":
            return "audio/wav"
        # OGG: OggS
        if content.startswith(b"OggS"):
            return "audio/ogg"
        # MP4 / MOV: ....ftyp
        if len(content) >= 12 and content[4:8] == b"ftyp":
            brand = content[8:12]
            if brand in (b"qt  ", b"moov"):
                return "video/quicktime"
            return "video/mp4"
        # WebM / Matroska: \x1a\x45\xdf\xa3
        if content.startswith(b"\x1a\x45\xdf\xa3"):
            return "video/webm"

    # Check for HTML content
    stripped_head = content[:512].lstrip()
    stripped_head_lower = stripped_head.lower()
    # SVG is XML, so it must be caught before the generic XML check (may follow an <?xml ?>, comment or doctype)
    if b"<svg" in content[:2048].lower() and not stripped_head_lower.startswith((b"<!doctype html", b"<html")):
        return "image/svg+xml"
    if (
        stripped_head_lower.startswith(b"<!doctype html")
        or stripped_head_lower.startswith(b"<html")
        or (stripped_head_lower.startswith(b"<!--") and b"<html" in stripped_head_lower)
    ):
        return "text/html"

    # XML document sniffing
    if (
        stripped_head_lower.startswith(b"<?xml")
        or (stripped_head_lower.startswith(b"<") and b"</" in stripped_head_lower and not stripped_head_lower.startswith(b"<html"))
    ):
        return "application/xml"

    # Attempt JSON parsing
    try:
        decoded = content.decode("utf-8")
        json.loads(decoded)
        return "application/json"
    except Exception:
        pass

    # Fallback to extension matching
    ext = Path(filename).suffix.lower().lstrip(".")
    extension_map = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "gif": "image/gif",
        "svg": "image/svg+xml",
        "mp3": "audio/mpeg",
        "wav": "audio/wav",
        "aac": "audio/aac",
        "m4a": "audio/mp4",
        "ogg": "audio/ogg",
        "mp4": "video/mp4",
        "webm": "video/webm",
        "mov": "video/quicktime",
        "json": "application/json",
        "html": "text/html",
        "htm": "text/html",
        "xml": "application/xml",
        "pdf": "application/pdf",
        "txt": "text/plain",
        "csv": "text/csv",
        "doc": "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xls": "application/vnd.ms-excel",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "zip": "application/zip",
        "rar": "application/vnd.rar",
        "7z": "application/x-7z-compressed",
        "tar": "application/x-tar",
        "gz": "application/gzip",
    }
    return extension_map.get(ext, "application/octet-stream")
