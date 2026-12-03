"""Bounded in-memory TTL/LRU caches for API keys, catalog responses, dashboard counts, and portal badges."""

import time
from collections import OrderedDict
from collections.abc import Hashable
from typing import Any

from config.settings import settings

_MISSING = object()


class TTLCache:
    """Bounded LRU cache with per-entry TTL expiration."""

    def __init__(self, max_entries: int = 512, default_ttl: float = 60.0) -> None:
        self.max_entries = max(1, int(max_entries))
        self.default_ttl = float(default_ttl)
        self._store: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()

    def get(self, key: Hashable, default: Any = None) -> Any:
        entry = self._store.get(key, _MISSING)
        if entry is _MISSING:
            return default
        expires_at, value = entry
        if expires_at <= time.monotonic():
            self._store.pop(key, None)
            return default
        self._store.move_to_end(key)
        return value

    def set(self, key: Hashable, value: Any, ttl: float | None = None) -> None:
        effective_ttl = self.default_ttl if ttl is None else float(ttl)
        if effective_ttl <= 0:
            self._store.pop(key, None)
            return
        expires_at = time.monotonic() + effective_ttl
        if key in self._store:
            self._store.move_to_end(key)
        self._store[key] = (expires_at, value)
        while len(self._store) > self.max_entries:
            self._store.popitem(last=False)

    def delete(self, key: Hashable) -> None:
        self._store.pop(key, None)

    def delete_where(self, predicate: Any) -> None:
        for k in [key for key in list(self._store.keys()) if predicate(key)]:
            self._store.pop(k, None)

    def clear(self) -> None:
        self._store.clear()


api_key_cache = TTLCache(max_entries=1024, default_ttl=max(1, settings.API_KEY_CACHE_TTL_SECONDS))
catalog_response_cache = TTLCache(
    max_entries=max(64, settings.CATALOG_CACHE_MAX_ENTRIES),
    default_ttl=max(1, settings.CATALOG_CACHE_TTL_SECONDS),
)
instance_version_cache = TTLCache(max_entries=2048, default_ttl=15.0)
materialized_ready_cache = TTLCache(max_entries=2048, default_ttl=60.0)
user_profile_cache = TTLCache(max_entries=1024, default_ttl=30.0)
badge_summary_cache = TTLCache(max_entries=1024, default_ttl=10.0)
dashboard_cache = TTLCache(max_entries=256, default_ttl=20.0)


def invalidate_instance_caches(instance_id: str) -> None:
    """Clear all in-process caches scoped to an app instance."""
    inst_str = str(instance_id)
    instance_version_cache.delete(inst_str)
    catalog_response_cache.delete_where(
        lambda k: isinstance(k, tuple) and len(k) >= 1 and k[0] == inst_str
    )


def invalidate_all_caches() -> None:
    """Clear all caches (primarily for test isolation)."""
    api_key_cache.clear()
    catalog_response_cache.clear()
    instance_version_cache.clear()
    materialized_ready_cache.clear()
    user_profile_cache.clear()
    badge_summary_cache.clear()
    dashboard_cache.clear()
