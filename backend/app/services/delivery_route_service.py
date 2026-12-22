"""Ruta real de recolección y entrega para el repartidor."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.services.route_service import haversine_km, route_geometry


def _parse_uuid(value, detail: str = "Pedido inválido") -> UUID:
    try:
        return UUID(str(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=404, detail=detail) from exc


async def _courier_origin(
    db: AsyncSession,
    dp: DeliveryPerson,
    lat: float | None,
    lng: float | None,
) -> dict | None:
    if lat is not None and lng is not None:
        return {"lat": float(lat), "lng": float(lng), "label": "Tu ubicación"}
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
        return {
            "lat": float(row["lat"]),
            "lng": float(row["lng"]),
            "label": "Tu ubicación",
        }
    return None


async def _restaurant_map(db: AsyncSession, ids: list) -> dict:
    if not ids:
        return {}
    rows = (
        await db.execute(
            text(
                """
                SELECT id::text AS id, name, address,
                       ST_Y(location::geometry) AS lat,
                       ST_X(location::geometry) AS lng
                FROM restaurants WHERE id = ANY(:ids)
                """
            ),
            {"ids": ids},
        )
    ).mappings().all()
    return {
        row["id"]: row
        for row in rows
        if row["lat"] is not None and row["lng"] is not None
    }


async def _order_delivery_point(db: AsyncSession, order_id) -> dict | None:
    row = (
        await db.execute(
            text(
                """
                SELECT ST_Y(delivery_location::geometry) AS lat,
                       ST_X(delivery_location::geometry) AS lng
                FROM orders WHERE id = :id
                """
            ),
            {"id": order_id},
        )
    ).mappings().first()
    if row and row["lat"] is not None and row["lng"] is not None:
        return {"lat": float(row["lat"]), "lng": float(row["lng"])}
    return None


def _nearest_sequence(stops: list[dict], origin: dict | None) -> list[dict]:
    remaining = list(stops)
    ordered: list[dict] = []
    current = origin
    while remaining:
        if current is None:
            nxt = remaining.pop(0)
        else:
            nxt = min(
                remaining,
                key=lambda stop: haversine_km(
                    current["lat"], current["lng"], stop["lat"], stop["lng"]
                ),
            )
            remaining.remove(nxt)
        ordered.append(nxt)
        current = nxt
    return ordered


async def _build_route(
    db: AsyncSession,
    origin: dict | None,
    stops: list[dict],
) -> dict:
    points = []
    if origin:
        points.append((origin["lat"], origin["lng"]))
    points.extend((stop["lat"], stop["lng"]) for stop in stops)
    geometry = await route_geometry(db, points)
    for index, stop in enumerate(stops, start=1):
        stop["sequence"] = index
    return {
        "origin": origin,
        "stops": stops,
        "geometry": geometry["coordinates"],
        "distance_km": geometry["distance_km"],
        "duration_min": geometry["duration_min"],
        "source": geometry["source"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


async def order_route(
    db: AsyncSession,
    dp: DeliveryPerson,
    order_id,
    lat: float | None = None,
    lng: float | None = None,
) -> dict:
    order_uuid = _parse_uuid(order_id)
    order = await db.scalar(select(Order).where(Order.id == order_uuid))
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if order.delivery_person_id != dp.id:
        raise HTTPException(status_code=403, detail="Este pedido no te pertenece")
    if order.status in ("delivered", "cancelled", "delivery_failed"):
        raise HTTPException(
            status_code=400, detail="El pedido ya no tiene una ruta activa"
        )
    origin = await _courier_origin(db, dp, lat, lng)
    stops: list[dict] = []
    picked_up = order.status in ("picked_up", "in_delivery")
    if not picked_up:
        restaurants = await _restaurant_map(db, [order.restaurant_id])
        restaurant = restaurants.get(str(order.restaurant_id))
        if restaurant:
            stops.append({
                "type": "pickup",
                "label": "Recoger",
                "order_id": str(order.id),
                "code": str(order.id)[:8],
                "name": restaurant["name"] or "Negocio",
                "address": restaurant["address"] or "",
                "lat": float(restaurant["lat"]),
                "lng": float(restaurant["lng"]),
            })
    delivery = await _order_delivery_point(db, order.id)
    if delivery:
        stops.append({
            "type": "delivery",
            "label": "Entregar",
            "order_id": str(order.id),
            "code": str(order.id)[:8],
            "name": "Entrega al cliente",
            "address": order.delivery_address or "",
            "lat": delivery["lat"],
            "lng": delivery["lng"],
        })
    if not stops:
        raise HTTPException(
            status_code=400,
            detail="No hay ubicaciones disponibles para calcular la ruta",
        )
    payload = await _build_route(db, origin, stops)
    payload.update({
        "mode": "order",
        "order_id": str(order.id),
        "title": f"Pedido #{str(order.id)[:8]}",
    })
    return payload


async def group_route(
    db: AsyncSession,
    dp: DeliveryPerson,
    group_id,
    lat: float | None = None,
    lng: float | None = None,
) -> dict:
    group_uuid = _parse_uuid(group_id, "Pedido múltiple inválido")
    group = await db.get(OrderGroup, group_uuid)
    if not group:
        raise HTTPException(
            status_code=404, detail="Pedido múltiple no encontrado"
        )
    children = list(
        (
            await db.execute(
                select(Order)
                .where(Order.parent_order_id == group_uuid)
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )
    active = [
        order
        for order in children
        if order.status not in ("cancelled", "delivery_failed")
    ]
    if not active:
        raise HTTPException(
            status_code=400,
            detail="El pedido múltiple no tiene subpedidos activos",
        )
    if any(order.delivery_person_id != dp.id for order in active):
        raise HTTPException(
            status_code=403,
            detail="Este pedido múltiple no te pertenece completo",
        )
    origin = await _courier_origin(db, dp, lat, lng)
    pickup_orders = [
        order
        for order in active
        if order.status not in ("picked_up", "delivered")
    ]
    restaurants = await _restaurant_map(
        db, list({order.restaurant_id for order in pickup_orders})
    )
    pickups: list[dict] = []
    for order in pickup_orders:
        restaurant = restaurants.get(str(order.restaurant_id))
        if not restaurant:
            continue
        pickups.append({
            "type": "pickup",
            "label": "Recoger",
            "order_id": str(order.id),
            "code": str(order.id)[:8],
            "name": restaurant["name"] or "Negocio",
            "address": restaurant["address"] or "",
            "lat": float(restaurant["lat"]),
            "lng": float(restaurant["lng"]),
        })
    pickups = _nearest_sequence(pickups, origin)
    stops = list(pickups)
    pending_delivery = [
        order for order in active if order.status != "delivered"
    ]
    if pending_delivery:
        base_order = pending_delivery[0]
        delivery = await _order_delivery_point(db, base_order.id)
        if delivery:
            stops.append({
                "type": "delivery",
                "label": "Entregar",
                "order_id": str(base_order.id),
                "code": str(group.id)[:8],
                "name": "Entrega al cliente",
                "address": base_order.delivery_address or "",
                "lat": delivery["lat"],
                "lng": delivery["lng"],
            })
    if not stops:
        raise HTTPException(
            status_code=400,
            detail="El pedido múltiple ya no tiene paradas pendientes",
        )
    payload = await _build_route(db, origin, stops)
    payload.update({
        "mode": "group",
        "group_id": str(group.id),
        "title": f"Pedido múltiple #{str(group.id)[:8]}",
    })
    return payload
