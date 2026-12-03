"""Isolated cryptographic primitives for the platform.

Owns all calls to hashlib, hmac, secrets, bcrypt, and itsdangerous.
Nothing outside this module should call cryptographic functions directly.
"""

import hashlib
import hmac
import secrets
import string
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import bcrypt
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from config.settings import settings

BASE62_ALPHABET = string.ascii_letters + string.digits


def _generate_base62_string(length: int) -> str:
    """Generate cryptographically secure random base62 string."""
    return "".join(secrets.choice(BASE62_ALPHABET) for _ in range(length))


def generate_key_pair() -> tuple[str, str, str]:
    """Generate API key components.

    Format: ak_<env>_<22-char id>_<32-char secret>

    Returns:
        tuple of (full_key, key_prefix, secret_hash)
    """
    env_str = settings.ENV.lower()[:4]
    key_id = _generate_base62_string(22)
    secret = _generate_base62_string(32)

    key_prefix = f"ak_{env_str}_{key_id}"
    full_key = f"{key_prefix}_{secret}"
    secret_hash = hash_secret(secret)

    return full_key, key_prefix, secret_hash


def hash_secret(secret: str) -> str:
    """Compute SHA-256 hex digest of secret."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def verify_secret(secret: str, stored_hash: str) -> bool:
    """Verify secret against stored SHA-256 hash using constant-time comparison."""
    computed_hash = hash_secret(secret)
    return hmac.compare_digest(computed_hash, stored_hash)


def hash_password(password: str) -> str:
    """Hash operator password using bcrypt with standard salt."""
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(password: str, hashed_password: str) -> bool:
    """Verify operator password against stored bcrypt hash."""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed_password.encode("utf-8"))
    except Exception:
        return False


def get_session_serializer() -> URLSafeTimedSerializer:
    """Return serializer for admin operator session cookies."""
    return URLSafeTimedSerializer(settings.ADMIN_SESSION_SECRET, salt="admin-cookie-session")


def sign_session(payload: dict[str, Any]) -> str:
    """Sign admin session payload into an encrypted/signed token."""
    serializer = get_session_serializer()
    return serializer.dumps(payload)


def read_session(token: str, max_age_seconds: int | None = None) -> dict[str, Any] | None:
    """Read and verify signed session token, returning payload or None if invalid/expired."""
    serializer = get_session_serializer()
    max_age = max_age_seconds or settings.ADMIN_SESSION_MAX_AGE_SECONDS
    try:
        return serializer.loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None


def get_fernet_cipher():
    """Return Fernet AES-128-CBC cipher derived deterministically from ADMIN_SESSION_SECRET."""
    import base64
    from cryptography.fernet import Fernet

    key = base64.urlsafe_b64encode(hashlib.sha256(settings.ADMIN_SESSION_SECRET.encode("utf-8")).digest())
    return Fernet(key)


def _encrypt_text(value: str) -> str:
    """Symmetrically encrypt sensitive plaintext with the application Fernet cipher."""
    cipher = get_fernet_cipher()
    return cipher.encrypt(value.encode("utf-8")).decode("utf-8")


def _decrypt_text(token: str) -> str:
    """Decrypt a Fernet-encrypted token back to plaintext."""
    cipher = get_fernet_cipher()
    return cipher.decrypt(token.encode("utf-8")).decode("utf-8")


def encrypt_password(password: str) -> str:
    """Symmetrically encrypt manager password for authorized admin 2FA recovery."""
    return _encrypt_text(password)


def decrypt_password(token: str) -> str:
    """Decrypt encrypted password with master cipher."""
    return _decrypt_text(token)


def encrypt_api_key(full_key: str) -> str:
    """Symmetrically encrypt an API key so authorized 2FA owners/admins can reveal it later."""
    return _encrypt_text(full_key)


def decrypt_api_key(token: str) -> str:
    """Decrypt a previously encrypted API key."""
    return _decrypt_text(token)


def _media_signing_key() -> bytes:
    """Return signing secret for static media HMAC tokens."""
    secret = settings.MEDIA_SIGNING_SECRET or settings.SECRET_KEY
    return secret.encode("utf-8")


def get_media_signature_bucket(ttl_seconds: int | None = None, now: int | None = None) -> int:
    """Return a quantized UNIX expiration timestamp so CDN/catalog responses share identical URLs."""
    ttl = max(1, int(ttl_seconds or settings.MEDIA_SIGNED_URL_TTL_SECONDS or 86400))
    step = max(1, min(3600, ttl // 4 or 1))
    ts = int(now if now is not None else time.time())
    return ((ts // step) * step) + ttl


def sign_media_url(
    url: str,
    *,
    ttl_seconds: int | None = None,
    exp: int | None = None,
) -> str:
    """Attach stateless quantized HMAC `?exp=&sig=` parameters to a protected `/static/` URL."""
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.path.startswith("/static/central_data/"):
        return url
    exp_val = int(exp) if exp is not None else get_media_signature_bucket(ttl_seconds)
    payload = f"{parts.path}:{exp_val}".encode("utf-8")
    sig = hmac.new(_media_signing_key(), payload, hashlib.sha256).hexdigest()[:32]
    query_items = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in ("exp", "sig", "api_key", "apiKey", "key")
    ]
    query_items.extend([("exp", str(exp_val)), ("sig", sig)])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_items), parts.fragment))


def verify_media_signature(
    path: str,
    exp: str | int | None,
    sig: str | None,
    *,
    now: int | None = None,
) -> tuple[bool, int]:
    """Verify a stateless media HMAC signature; returns `(is_valid, remaining_ttl_seconds)`."""
    if not path or exp is None or not sig:
        return False, 0
    try:
        exp_val = int(exp)
    except (TypeError, ValueError):
        return False, 0

    ts = int(now if now is not None else time.time())
    remaining = exp_val - ts
    if remaining <= 0:
        return False, 0

    clean_path = path.split("?", 1)[0]
    payload = f"{clean_path}:{exp_val}".encode("utf-8")
    expected = hmac.new(_media_signing_key(), payload, hashlib.sha256).hexdigest()[:32]
    if hmac.compare_digest(expected, str(sig).strip()):
        return True, remaining
    return False, 0
