"""Caché corto para respuestas públicas de negocios y menús."""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from typing import Any

_CACHE: OrderedDict[str, tuple[float, Any]] = OrderedDict()
_TTL_SECONDS = 15.0
_MAX_ENTRIES = 256


def _disabled() -> bool:
    return bool(os.getenv("PYTEST_CURRENT_TEST"))


def get(key: str) -> Any | None:
    if _disabled():
        return None
    item = _CACHE.get(key)
    if not item:
        return None
    created, value = item
    if time.monotonic() - created > _TTL_SECONDS:
        _CACHE.pop(key, None)
        return None
    _CACHE.move_to_end(key)
    return value


def put(key: str, value: Any) -> None:
    if _disabled():
        return
    _CACHE[key] = (time.monotonic(), value)
    _CACHE.move_to_end(key)
    while len(_CACHE) > _MAX_ENTRIES:
        _CACHE.popitem(last=False)


def clear() -> None:
    _CACHE.clear()
