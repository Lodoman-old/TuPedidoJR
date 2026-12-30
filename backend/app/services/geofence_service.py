"""Validación de proximidad del repartidor al confirmar una entrega."""
from __future__ import annotations

import logging

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.delivery_person import DeliveryPerson
from app.services.order_service import get_setting_value
from app.services.route_service import haversine_km

logger = logging.getLogger(__name__)

DEFAULT_RADIUS_KM = 0.25
ALLOWED_TARGETS = {
    ("orders", "delivery_location"),
    ("shipments", "delivery_location"),
    ("mandados", "delivery_location"),
}


async def _courier_coords(
    db: AsyncSession,
    dp: DeliveryPerson,
    lat: float | None,
    lng: float | None,
) -> tuple[float | None, float | None]:
    if lat is not None and lng is not None:
        return float(lat), float(lng)
    row = (
        await db.execute(
            text(
                """
                SELECT ST_Y(current_location::geometry) AS lat,
                       ST_X(current_location::geometry) AS lng
                FROM delivery_persons WHERE id = :id
                """
            ),
            {"id": dp.id},
        )
    ).mappings().first()
    if row and row["lat"] is not None and row["lng"] is not None:
        return float(row["lat"]), float(row["lng"])
    return None, None


async def _target_point(
    db: AsyncSession, table: str, entity_id, column: str = "delivery_location"
) -> tuple[float | None, float | None]:
    if (table, column) not in ALLOWED_TARGETS:
        raise ValueError("Destino de geocerca inválido")
    row = (
        await db.execute(
            text(
                f"""
                SELECT ST_Y({column}::geometry) AS lat,
                       ST_X({column}::geometry) AS lng
                FROM {table} WHERE id = :id
                """
            ),
            {"id": entity_id},
        )
    ).mappings().first()
    if row and row["lat"] is not None and row["lng"] is not None:
        return float(row["lat"]), float(row["lng"])
    return None, None


async def geofence_settings(db: AsyncSession) -> tuple[bool, float]:
    enabled = (
        await get_setting_value(db, "DELIVERY_GEOFENCE_ENABLED", "true")
    ).lower() == "true"
    try:
        radius_km = float(
            await get_setting_value(
                db, "DELIVERY_GEOFENCE_RADIUS_KM", str(DEFAULT_RADIUS_KM)
            )
        )
    except (TypeError, ValueError):
        radius_km = DEFAULT_RADIUS_KM
    return enabled, max(0.0, radius_km) * 1000.0


async def ensure_delivery_near(
    db: AsyncSession,
    dp: DeliveryPerson,
    target_lat: float | None,
    target_lng: float | None,
    *,
    lat: float | None = None,
    lng: float | None = None,
    label: str = "la dirección de entrega",
) -> float | None:
    """Valida que el repartidor esté dentro del radio permitido.

    Devuelve la distancia en metros cuando se pudo validar, o ``None`` si la
    validación está desactivada o el destino no tiene coordenadas.
    """
    enabled, radius_m = await geofence_settings(db)
    if not enabled or radius_m <= 0:
        return None
    if target_lat is None or target_lng is None:
        return None
    cur_lat, cur_lng = await _courier_coords(db, dp, lat, lng)
    if cur_lat is None or cur_lng is None:
        raise HTTPException(
            status_code=400,
            detail="Activa tu ubicación para confirmar la entrega.",
        )
    distance_m = (
        haversine_km(cur_lat, cur_lng, float(target_lat), float(target_lng))
        * 1000.0
    )
    if distance_m > radius_m:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Estás a {round(distance_m)} m de {label}. Debes estar a menos "
                f"de {round(radius_m)} m para confirmar la entrega."
            ),
        )
    return round(distance_m, 1)


async def ensure_delivery_near_entity(
    db: AsyncSession,
    dp: DeliveryPerson,
    table: str,
    entity_id,
    *,
    lat: float | None = None,
    lng: float | None = None,
    label: str = "la dirección de entrega",
) -> float | None:
    target_lat, target_lng = await _target_point(db, table, entity_id)
    return await ensure_delivery_near(
        db, dp, target_lat, target_lng, lat=lat, lng=lng, label=label
    )
