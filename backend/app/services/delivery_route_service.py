"""Ruta real de recolección y entrega para el repartidor."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.delivery_person import DeliveryPerson
from app.models.mandado import Mandado
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.shipment import Shipment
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


async def _shipment_delivery_point(db: AsyncSession, shipment_id) -> dict | None:
    row = (
        await db.execute(
            text(
                """
                SELECT ST_Y(delivery_location::geometry) AS lat,
                       ST_X(delivery_location::geometry) AS lng
                FROM shipments WHERE id = :id
                """
            ),
            {"id": shipment_id},
        )
    ).mappings().first()
    if row and row["lat"] is not None and row["lng"] is not None:
        return {"lat": float(row["lat"]), "lng": float(row["lng"])}
    return None


async def _mandado_points(db: AsyncSession, mandado_id) -> dict:
    row = (
        await db.execute(
            text(
                """
                SELECT ST_Y(delivery_location::geometry) AS delivery_lat,
                       ST_X(delivery_location::geometry) AS delivery_lng,
                       ST_Y(pickup_location::geometry) AS pickup_lat,
                       ST_X(pickup_location::geometry) AS pickup_lng
                FROM mandados WHERE id = :id
                """
            ),
            {"id": mandado_id},
        )
    ).mappings().first()
    return dict(row) if row else {}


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


async def shipment_route(
    db: AsyncSession,
    dp: DeliveryPerson,
    shipment_id,
    lat: float | None = None,
    lng: float | None = None,
) -> dict:
    shipment_uuid = _parse_uuid(shipment_id, "Envío inválido")
    shipment = await db.get(Shipment, shipment_uuid)
    if not shipment:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    if shipment.delivery_person_id != dp.id:
        raise HTTPException(
            status_code=403, detail="Este envío no te pertenece"
        )
    if shipment.status in ("delivered", "failed", "cancelled"):
        raise HTTPException(
            status_code=400,
            detail="El envío ya no tiene una ruta activa",
        )
    origin = await _courier_origin(db, dp, lat, lng)
    code = f"ENV-{str(shipment.id)[:6].upper()}"
    stops: list[dict] = []
    if shipment.status != "picked_up":
        restaurants = await _restaurant_map(db, [shipment.store_id])
        store = restaurants.get(str(shipment.store_id))
        if store:
            stops.append({
                "type": "pickup",
                "label": "Recoger paquete",
                "order_id": str(shipment.id),
                "code": code,
                "name": store["name"] or "Negocio",
                "address": store["address"] or "",
                "lat": float(store["lat"]),
                "lng": float(store["lng"]),
            })
    delivery = await _shipment_delivery_point(db, shipment.id)
    if delivery:
        stops.append({
            "type": "delivery",
            "label": "Entregar paquete",
            "order_id": str(shipment.id),
            "code": code,
            "name": f"Entrega a {shipment.recipient_name}",
            "address": shipment.delivery_address or "",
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
        "mode": "shipment",
        "shipment_id": str(shipment.id),
        "title": f"Envío {code}",
    })
    return payload


async def mandado_route(
    db: AsyncSession,
    dp: DeliveryPerson,
    mandado_id,
    lat: float | None = None,
    lng: float | None = None,
) -> dict:
    mandado_uuid = _parse_uuid(mandado_id, "Mandado inválido")
    mandado = await db.get(Mandado, mandado_uuid)
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.delivery_person_id != dp.id:
        raise HTTPException(
            status_code=403, detail="Este mandado no te pertenece"
        )
    if mandado.status in ("completed", "cancelled", "delivery_failed"):
        raise HTTPException(
            status_code=400,
            detail="El mandado ya no tiene una ruta activa",
        )
    origin = await _courier_origin(db, dp, lat, lng)
    points = await _mandado_points(db, mandado.id)
    stops: list[dict] = []
    pending_pickup = mandado.status in ("accepted", "buying")
    if pending_pickup:
        if points.get("pickup_lat") is None or points.get("pickup_lng") is None:
            raise HTTPException(
                status_code=400,
                detail="Confirma la tienda y su ubicación para calcular la ruta.",
            )
        stops.append({
            "type": "pickup",
            "label": "Comprar",
            "order_id": str(mandado.id),
            "code": str(mandado.id)[:6].upper(),
            "name": mandado.pickup_address or "Punto de compra",
            "address": mandado.pickup_address or "",
            "lat": float(points["pickup_lat"]),
            "lng": float(points["pickup_lng"]),
        })
    if points.get("delivery_lat") is not None and points.get("delivery_lng") is not None:
        stops.append({
            "type": "delivery",
            "label": "Entregar",
            "order_id": str(mandado.id),
            "code": str(mandado.id)[:6].upper(),
            "name": "Entrega al cliente",
            "address": mandado.delivery_address or "",
            "lat": float(points["delivery_lat"]),
            "lng": float(points["delivery_lng"]),
        })
    if not stops:
        raise HTTPException(
            status_code=400,
            detail="No hay ubicaciones disponibles para calcular la ruta",
        )
    payload = await _build_route(db, origin, stops)
    payload.update({
        "mode": "mandado",
        "mandado_id": str(mandado.id),
        "title": f"Mandado #{str(mandado.id)[:8]}",
    })
    return payload


def _optimized_sequence(stops: list[dict], origin: dict | None) -> list[dict]:
    """Ordena paradas por cercanía respetando recogidas antes de entregas."""
    remaining = list(stops)
    ordered: list[dict] = []
    done: set[str] = set()
    current = origin
    while remaining:
        eligible = [
            stop
            for stop in remaining
            if all(key in done for key in stop.get("_requires") or [])
        ]
        if not eligible:
            eligible = remaining
        if current is None:
            nxt = eligible[0]
        else:
            nxt = min(
                eligible,
                key=lambda stop: haversine_km(
                    current["lat"], current["lng"], stop["lat"], stop["lng"]
                ),
            )
        remaining.remove(nxt)
        done.update(nxt.get("_provides") or [])
        ordered.append(nxt)
        current = nxt
    return ordered


async def grouped_route(
    db: AsyncSession,
    dp: DeliveryPerson,
    lat: float | None = None,
    lng: float | None = None,
) -> dict:
    """Ruta combinada de todos los servicios activos del repartidor."""
    origin = await _courier_origin(db, dp, lat, lng)
    stops: list[dict] = []
    warnings: list[str] = []
    service_keys: set[str] = set()

    orders = list(
        (
            await db.execute(
                select(Order)
                .where(
                    Order.delivery_person_id == dp.id,
                    Order.status.notin_(
                        ("delivered", "cancelled", "delivery_failed")
                    ),
                )
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )
    pickup_orders = [
        order
        for order in orders
        if order.status not in ("picked_up", "in_delivery", "delivered")
    ]
    restaurants = await _restaurant_map(
        db, list({order.restaurant_id for order in pickup_orders})
    )
    group_pickups: dict[str, list[str]] = {}
    for order in orders:
        delivery_key = (
            f"group:{order.parent_order_id}"
            if order.parent_order_id
            else f"order:{order.id}"
        )
        group_pickups.setdefault(delivery_key, [])
        if order.status in ("picked_up", "in_delivery"):
            continue
        restaurant = restaurants.get(str(order.restaurant_id))
        if not restaurant:
            warnings.append(
                f"Pedido #{str(order.id)[:8]}: el negocio no tiene ubicación en el mapa."
            )
            continue
        pickup_key = f"pickup:order:{order.id}"
        group_pickups[delivery_key].append(pickup_key)
        if order.parent_order_id:
            service_keys.add(f"group:{order.parent_order_id}")
        else:
            service_keys.add(f"order:{order.id}")
        stops.append({
            "type": "pickup",
            "label": "Recoger pedido",
            "service_type": "group" if order.parent_order_id else "order",
            "service_id": str(order.parent_order_id or order.id),
            "order_id": str(order.id),
            "code": str(order.id)[:8].upper(),
            "name": restaurant["name"] or "Negocio",
            "address": restaurant["address"] or "",
            "lat": float(restaurant["lat"]),
            "lng": float(restaurant["lng"]),
            "_requires": [],
            "_provides": [pickup_key],
        })

    seen_delivery: set[str] = set()
    for order in orders:
        delivery_key = (
            f"group:{order.parent_order_id}"
            if order.parent_order_id
            else f"order:{order.id}"
        )
        if delivery_key in seen_delivery:
            continue
        seen_delivery.add(delivery_key)
        if order.parent_order_id:
            siblings = [
                sibling
                for sibling in orders
                if sibling.parent_order_id == order.parent_order_id
                and sibling.status != "delivered"
            ]
            if not siblings:
                continue
            base = siblings[0]
            code = str(order.parent_order_id)[:8].upper()
            label = f"Entregar pedido múltiple #{code}"
            name = "Entrega al cliente"
            service_type = "group"
            service_id = str(order.parent_order_id)
            requires = list(dict.fromkeys(group_pickups.get(delivery_key, [])))
        else:
            base = order
            code = str(order.id)[:8].upper()
            label = "Entregar pedido"
            name = "Entrega al cliente"
            service_type = "order"
            service_id = str(order.id)
            requires = list(dict.fromkeys(group_pickups.get(delivery_key, [])))
        delivery = await _order_delivery_point(db, base.id)
        if not delivery:
            warnings.append(
                f"Pedido #{str(base.id)[:8]}: falta la ubicación de entrega."
            )
            continue
        service_keys.add(f"{service_type}:{service_id}")
        stops.append({
            "type": "delivery",
            "label": label,
            "service_type": service_type,
            "service_id": service_id,
            "order_id": str(base.id),
            "code": code,
            "name": name,
            "address": base.delivery_address or "",
            "lat": delivery["lat"],
            "lng": delivery["lng"],
            "_requires": requires,
            "_provides": [f"delivery:{delivery_key}"],
        })

    shipments = list(
        (
            await db.execute(
                select(Shipment)
                .where(
                    Shipment.delivery_person_id == dp.id,
                    Shipment.status.notin_(
                        ("delivered", "failed", "cancelled")
                    ),
                )
                .order_by(Shipment.created_at, Shipment.id)
            )
        ).scalars().all()
    )
    if shipments:
        stores = await _restaurant_map(
            db,
            list({s.store_id for s in shipments if s.status != "picked_up"}),
        )
        for shipment in shipments:
            code = f"ENV-{str(shipment.id)[:6].upper()}"
            service_keys.add(f"shipment:{shipment.id}")
            pickup_key = f"pickup:shipment:{shipment.id}"
            requires: list[str] = []
            if shipment.status != "picked_up":
                store = stores.get(str(shipment.store_id))
                if store:
                    stops.append({
                        "type": "pickup",
                        "label": "Recoger paquete",
                        "service_type": "shipment",
                        "service_id": str(shipment.id),
                        "order_id": str(shipment.id),
                        "code": code,
                        "name": store["name"] or "Negocio",
                        "address": store["address"] or "",
                        "lat": float(store["lat"]),
                        "lng": float(store["lng"]),
                        "_requires": [],
                        "_provides": [pickup_key],
                    })
                    requires = [pickup_key]
                else:
                    warnings.append(
                        f"Envío {code}: el negocio no tiene ubicación en el mapa."
                    )
            delivery = await _shipment_delivery_point(db, shipment.id)
            if delivery:
                stops.append({
                    "type": "delivery",
                    "label": "Entregar paquete",
                    "service_type": "shipment",
                    "service_id": str(shipment.id),
                    "order_id": str(shipment.id),
                    "code": code,
                    "name": f"Entrega a {shipment.recipient_name}",
                    "address": shipment.delivery_address or "",
                    "lat": delivery["lat"],
                    "lng": delivery["lng"],
                    "_requires": requires,
                    "_provides": [f"delivery:shipment:{shipment.id}"],
                })
            else:
                warnings.append(
                    f"Envío {code}: falta la ubicación de entrega."
                )

    mandados = list(
        (
            await db.execute(
                select(Mandado)
                .where(
                    Mandado.delivery_person_id == dp.id,
                    Mandado.status.notin_(
                        ("completed", "cancelled", "delivery_failed")
                    ),
                )
                .order_by(Mandado.created_at, Mandado.id)
            )
        ).scalars().all()
    )
    for mandado in mandados:
        points = await _mandado_points(db, mandado.id)
        code = f"#{str(mandado.id)[:8]}"
        pending_pickup = mandado.status in ("accepted", "buying")
        requires = []
        if pending_pickup:
            if (
                points.get("pickup_lat") is None
                or points.get("pickup_lng") is None
            ):
                warnings.append(
                    f"Mandado {code}: confirma la tienda para incluirlo en la ruta."
                )
                continue
            pickup_key = f"pickup:mandado:{mandado.id}"
            stops.append({
                "type": "pickup",
                "label": "Comprar mandado",
                "service_type": "mandado",
                "service_id": str(mandado.id),
                "order_id": str(mandado.id),
                "code": code,
                "name": mandado.pickup_address or "Punto de compra",
                "address": mandado.pickup_address or "",
                "lat": float(points["pickup_lat"]),
                "lng": float(points["pickup_lng"]),
                "_requires": [],
                "_provides": [pickup_key],
            })
            requires = [pickup_key]
        if (
            points.get("delivery_lat") is not None
            and points.get("delivery_lng") is not None
        ):
            service_keys.add(f"mandado:{mandado.id}")
            stops.append({
                "type": "delivery",
                "label": "Entregar mandado",
                "service_type": "mandado",
                "service_id": str(mandado.id),
                "order_id": str(mandado.id),
                "code": code,
                "name": "Entrega al cliente",
                "address": mandado.delivery_address or "",
                "lat": float(points["delivery_lat"]),
                "lng": float(points["delivery_lng"]),
                "_requires": requires,
                "_provides": [f"delivery:mandado:{mandado.id}"],
            })
        elif not pending_pickup:
            warnings.append(
                f"Mandado {code}: falta la ubicación de entrega."
            )

    if not stops:
        if warnings:
            raise HTTPException(status_code=400, detail=warnings[0])
        raise HTTPException(
            status_code=400,
            detail="No tienes servicios activos para armar una ruta.",
        )

    ordered = _optimized_sequence(stops, origin)
    for stop in ordered:
        stop.pop("_requires", None)
        stop.pop("_provides", None)

    payload = await _build_route(db, origin, ordered)
    count = len(ordered)
    payload.update({
        "mode": "grouped",
        "service_count": len(service_keys),
        "title": f"Ruta agrupada ({count} parada{'s' if count != 1 else ''})",
        "warnings": warnings,
    })
    return payload
