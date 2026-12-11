"""Caché corto de configuraciones para evitar consultas repetidas."""
from __future__ import annotations

import os
import time

_CACHE: dict[str, tuple[float, str | None]] = {}
_TTL_SECONDS = 10.0


def _disabled() -> bool:
    return bool(os.getenv("PYTEST_CURRENT_TEST"))


def get(key: str) -> tuple[bool, str | None]:
    if _disabled():
        return False, None
    item = _CACHE.get(key)
    if not item:
        return False, None
    created, value = item
    if time.monotonic() - created > _TTL_SECONDS:
        _CACHE.pop(key, None)
        return False, None
    return True, value


def put(key: str, value: str | None) -> None:
    if _disabled():
        return
    _CACHE[key] = (time.monotonic(), value)


def clear() -> None:
    _CACHE.clear()
