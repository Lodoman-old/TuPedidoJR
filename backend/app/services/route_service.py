import asyncio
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
_GEOMETRY_CACHE: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
_GEOMETRY_CACHE_MAX = 128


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
    _GEOMETRY_CACHE.clear()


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


async def route_geometry(
    db: AsyncSession,
    points: list[tuple[float, float]],
) -> dict:
    """Ruta real por calles entre varios puntos (lat, lng).

    Devuelve ``coordinates`` como pares ``[lat, lng]`` listos para Leaflet.
    Usa OSRM con geometría completa; si no está disponible cae a una línea
    recta entre los puntos.
    """
    clean = [
        (float(lat), float(lng))
        for lat, lng in points
        if lat is not None and lng is not None
    ]
    if not clean:
        return {
            "coordinates": [],
            "distance_km": 0.0,
            "duration_min": 0.0,
            "source": "lineal",
        }
    if len(clean) == 1:
        return {
            "coordinates": [[clean[0][0], clean[0][1]]],
            "distance_km": 0.0,
            "duration_min": 0.0,
            "source": "lineal",
        }
    key = tuple((round(lat, 4), round(lng, 4)) for lat, lng in clean)
    if not os.getenv("PYTEST_CURRENT_TEST"):
        cache_item = _GEOMETRY_CACHE.get(key)
        if cache_item and time.monotonic() - cache_item[0] <= _ROUTE_CACHE_TTL:
            _GEOMETRY_CACHE.move_to_end(key)
            return cache_item[1]
    osrm_url = (await get_setting(db, "OSRM_URL", "") or "").strip()
    if osrm_url:
        try:
            coords = ";".join(f"{lng},{lat}" for lat, lng in clean)
            url = f"{osrm_url.rstrip('/')}/route/v1/driving/{coords}"
            async with httpx.AsyncClient(timeout=6) as client:
                response = await client.get(
                    url,
                    params={
                        "overview": "full",
                        "geometries": "geojson",
                        "alternatives": "false",
                    },
                )
            if response.status_code == 200:
                data = response.json()
                routes = data.get("routes") or []
                if routes:
                    route = routes[0]
                    geometry = (
                        (route.get("geometry") or {}).get("coordinates") or []
                    )
                    coordinates = [
                        [float(lat), float(lng)] for lng, lat in geometry
                    ] or [[lat, lng] for lat, lng in clean]
                    result = {
                        "coordinates": coordinates,
                        "distance_km": round(float(route["distance"]) / 1000.0, 2),
                        "duration_min": round(float(route["duration"]) / 60.0, 1),
                        "source": "osrm",
                    }
                    _GEOMETRY_CACHE[key] = (time.monotonic(), result)
                    _GEOMETRY_CACHE.move_to_end(key)
                    while len(_GEOMETRY_CACHE) > _GEOMETRY_CACHE_MAX:
                        _GEOMETRY_CACHE.popitem(last=False)
                    return result
            logger.warning("OSRM no devolvió geometría: %s", response.text[:200])
        except Exception as exc:
            logger.warning("OSRM no disponible para geometría: %s", exc)
    distance = 0.0
    for index in range(1, len(clean)):
        distance += haversine_km(*clean[index - 1], *clean[index])
    try:
        factor = float(await get_setting(db, "ROUTE_DISTANCE_FACTOR", "1.0") or "1.0")
    except (TypeError, ValueError):
        factor = 1.0
    distance *= max(factor, 0.1)
    result = {
        "coordinates": [[lat, lng] for lat, lng in clean],
        "distance_km": round(distance, 2),
        "duration_min": round(distance / 25.0 * 60.0, 1),
        "source": "lineal",
    }
    _GEOMETRY_CACHE[key] = (time.monotonic(), result)
    _GEOMETRY_CACHE.move_to_end(key)
    while len(_GEOMETRY_CACHE) > _GEOMETRY_CACHE_MAX:
        _GEOMETRY_CACHE.popitem(last=False)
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


async def route_distances_bulk(
    db: AsyncSession,
    pairs: list[tuple[float, float, float, float] | None],
    average_speed_kmh: float = 25.0,
) -> list[tuple[float, str] | None]:
    """Return route distances for several origin/destination pairs.

    Uses the same OSRM lookup, cache keys and linear fallback as
    ``route_info`` so list estimates match order checkout calculations.
    """
    results: list[tuple[float, str] | None] = [None] * len(pairs)
    missing: list[tuple[int, float, float, float, float, tuple]] = []
    for index, pair in enumerate(pairs):
        if pair is None:
            continue
        lat1, lng1, lat2, lng2 = pair
        cache_key = (
            round(lat1, 3),
            round(lng1, 3),
            round(lat2, 3),
            round(lng2, 3),
            round(average_speed_kmh, 1),
        )
        cached = _route_cache_get(cache_key)
        if cached is not None:
            results[index] = (cached[0], cached[2])
        else:
            missing.append((index, lat1, lng1, lat2, lng2, cache_key))

    unresolved: list[tuple[int, float, float, float, float, tuple]] = []
    if missing:
        osrm_url = (await get_setting(db, "OSRM_URL", "") or "").strip()
        if osrm_url:
            async with httpx.AsyncClient(timeout=4) as client:
                async def fetch(entry):
                    index, lat1, lng1, lat2, lng2, cache_key = entry
                    url = (
                        f"{osrm_url.rstrip('/')}/route/v1/driving/"
                        f"{lng1},{lat1};{lng2},{lat2}"
                    )
                    try:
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
                                _route_cache_set(cache_key, (distance, duration, "osrm"))
                                return index, (distance, "osrm")
                        logger.warning("OSRM no devolvió ruta: %s", response.text[:200])
                    except Exception as exc:
                        logger.warning("OSRM no disponible, usando distancia lineal: %s", exc)
                    return index, None

                fetched = await asyncio.gather(*(fetch(entry) for entry in missing))
            unresolved_by_index = {
                entry[0]: entry for entry in missing
            }
            for index, outcome in fetched:
                if outcome is not None:
                    results[index] = outcome
                else:
                    unresolved.append(unresolved_by_index[index])
        else:
            unresolved = list(missing)

    if unresolved:
        try:
            factor = float(await get_setting(db, "ROUTE_DISTANCE_FACTOR", "1.0") or "1.0")
        except (TypeError, ValueError):
            factor = 1.0
        factor = max(factor, 0.1)
        for index, lat1, lng1, lat2, lng2, cache_key in unresolved:
            distance = haversine_km(lat1, lng1, lat2, lng2) * factor
            duration = (distance / max(average_speed_kmh, 5.0)) * 60.0
            _route_cache_set(cache_key, (distance, duration, "lineal"))
            results[index] = (distance, "lineal")
    return results
