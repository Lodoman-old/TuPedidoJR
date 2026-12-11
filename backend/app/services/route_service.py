import logging
import math
import os
import time
from collections import OrderedDict

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.setting_service import get_setting

logger = logging.getLogger(__name__)

_ROUTE_CACHE: OrderedDict[tuple, tuple[float, tuple[float, float, str]]] = OrderedDict()
_ROUTE_CACHE_TTL = 45.0
_ROUTE_CACHE_MAX = 512


def _route_cache_get(key: tuple):
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    item = _ROUTE_CACHE.get(key)
    if not item:
        return None
    created, value = item
    if time.monotonic() - created > _ROUTE_CACHE_TTL:
        _ROUTE_CACHE.pop(key, None)
        return None
    _ROUTE_CACHE.move_to_end(key)
    return value


def _route_cache_set(key: tuple, value: tuple[float, float, str]):
    _ROUTE_CACHE[key] = (time.monotonic(), value)
    _ROUTE_CACHE.move_to_end(key)
    while len(_ROUTE_CACHE) > _ROUTE_CACHE_MAX:
        _ROUTE_CACHE.popitem(last=False)


def clear_route_cache() -> None:
    _ROUTE_CACHE.clear()


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlng / 2) ** 2
    )
    return 2 * radius * math.asin(math.sqrt(a))


async def route_info(
    db: AsyncSession,
    lat1: float,
    lng1: float,
    lat2: float,
    lng2: float,
    average_speed_kmh: float = 25.0,
) -> tuple[float, float, str]:
    """Return (distance_km, duration_min, source) between two points.

    If ``OSRM_URL`` is configured (self-hosted OSRM), returns the real driving
    route distance and duration. Otherwise falls back to straight-line distance
    multiplied by ``ROUTE_DISTANCE_FACTOR`` and an average speed.
    """
    osrm_url = (await get_setting(db, "OSRM_URL", "") or "").strip()
    cache_key = (
        round(lat1, 3),
        round(lng1, 3),
        round(lat2, 3),
        round(lng2, 3),
        round(average_speed_kmh, 1),
    )
    cached = _route_cache_get(cache_key)
    if cached is not None:
        return cached
    if osrm_url:
        try:
            url = (
                f"{osrm_url.rstrip('/')}/route/v1/driving/"
                f"{lng1},{lat1};{lng2},{lat2}"
            )
            async with httpx.AsyncClient(timeout=4) as client:
                response = await client.get(
                    url,
                    params={"overview": "false", "alternatives": "false"},
                )
            if response.status_code == 200:
                data = response.json()
                routes = data.get("routes") or []
                if routes:
                    distance = float(routes[0]["distance"]) / 1000.0
                    duration = float(routes[0]["duration"]) / 60.0
                    result = (distance, duration, "osrm")
                    _route_cache_set(cache_key, result)
                    return result
            logger.warning("OSRM no devolvió ruta: %s", response.text[:200])
        except Exception as exc:
            logger.warning("OSRM no disponible, usando distancia lineal: %s", exc)

    distance = haversine_km(lat1, lng1, lat2, lng2)
    try:
        factor = float(await get_setting(db, "ROUTE_DISTANCE_FACTOR", "1.0") or "1.0")
    except (TypeError, ValueError):
        factor = 1.0
    distance = distance * max(factor, 0.1)
    duration = (distance / max(average_speed_kmh, 5.0)) * 60.0
    result = (distance, duration, "lineal")
    _route_cache_set(cache_key, result)
    return result


async def route_distance_km(
    db: AsyncSession,
    lat1: float,
    lng1: float,
    lat2: float,
    lng2: float,
) -> tuple[float, str]:
    distance, _duration, source = await route_info(db, lat1, lng1, lat2, lng2)
    return distance, source
