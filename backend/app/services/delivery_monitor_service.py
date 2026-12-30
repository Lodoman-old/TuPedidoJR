"""Monitor de reparto y sugerencias para agrupar pedidos cercanos.

No usa horarios ni zonas: los repartidores se conectan y desconectan cuando
quieren. Las sugerencias solo agrupan pedidos que están cerca y todavía no
tienen repartidor.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order
from app.services.courier_limits import active_service_count, service_limits
from app.services.order_service import get_setting_value

ACTIVE_STATUSES = ("pending", "confirmed", "awaiting_courier", "preparing", "ready", "in_delivery", "picked_up")
WAITING_STATUSES = ("preparing", "ready", "awaiting_courier")
STATUS_LABELS = {
    "pending": "Pendiente",
    "confirmed": "Confirmado",
    "awaiting_courier": "Esperando repartidor",
    "preparing": "Preparando",
    "ready": "Listo",
    "in_delivery": "En reparto",
    "picked_up": "Recogido",
    "delivered": "Entregado",
    "cancelled": "Cancelado",
    "delivery_failed": "No entregado",
}


def _money(value) -> str:
    return f"{float(value or 0):.2f}"


def _haversine_km(lat1, lng1, lat2, lng2) -> float:
    if None in (lat1, lng1, lat2, lng2):
        return 0.0
    radius = 6371.0
    dlat = math.radians(float(lat2) - float(lat1))
    dlng = math.radians(float(lng2) - float(lng1))
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(float(lat1)))
        * math.cos(math.radians(float(lat2)))
        * math.sin(dlng / 2) ** 2
    )
    return radius * 2 * math.asin(math.sqrt(a))


def _point_distance(a: dict, b: dict) -> float:
    return _haversine_km(a["lat"], a["lng"], b["lat"], b["lng"])


def _nearest_order(start: dict, candidates: list[dict]) -> list[dict]:
    remaining = list(candidates)
    ordered = []
    current = start
    while remaining:
        nxt = min(remaining, key=lambda item: _point_distance(current, item))
        ordered.append(nxt)
        remaining.remove(nxt)
        current = nxt
    return ordered


def _route_for_group(group: list[dict]) -> dict:
    pickups = [
        {
            "type": "pickup",
            "order_id": order["id"],
            "order_code": order["code"],
            "name": order["restaurant_name"],
            "address": order.get("restaurant_address") or order["restaurant_name"],
            "lat": order["restaurant_lat"],
            "lng": order["restaurant_lng"],
        }
        for order in group
    ]
    deliveries = [
        {
            "type": "delivery",
            "order_id": order["id"],
            "order_code": order["code"],
            "name": f"Pedido #{order['code']}",
            "address": order["delivery_address"],
            "lat": order["delivery_lat"],
            "lng": order["delivery_lng"],
        }
        for order in group
    ]
    start = pickups[0] if pickups else deliveries[0]
    ordered_pickups = _nearest_order(start, pickups)
    ordered_deliveries = _nearest_order(
        ordered_pickups[-1] if ordered_pickups else start,
        deliveries,
    )
    stops = ordered_pickups + ordered_deliveries
    total_km = 0.0
    for index, stop in enumerate(stops):
        stop["sequence"] = index + 1
        stop["distance_from_previous_km"] = (
            0.0 if index == 0 else round(_point_distance(stops[index - 1], stop), 2)
        )
        total_km += stop["distance_from_previous_km"]
    return {"stops": stops, "total_km": round(total_km, 2)}


async def delivery_monitor(db: AsyncSession) -> dict:
    max_services, warn_services = await service_limits(db)
    try:
        radius_km = float(await get_setting_value(db, "DELIVERY_BATCH_RADIUS_KM", "1.5"))
    except (TypeError, ValueError):
        radius_km = 1.5
    try:
        max_group = int(await get_setting_value(db, "DELIVERY_BATCH_MAX_ORDERS", "3"))
    except (TypeError, ValueError):
        max_group = 3
    auto_group_enabled = (
        await get_setting_value(db, "DELIVERY_AUTO_GROUP_ENABLED", "true")
    ).lower() == "true"
    radius_km = max(0.2, min(radius_km, 10.0))
    max_group = max(2, min(max_group, max(1, max_services)))

    courier_rows = (
        await db.execute(
            text(
                """
                SELECT dp.id, u.name, u.email, u.phone, u.is_active,
                       dp.is_available, dp.vehicle_type, dp.updated_at,
                       u.last_seen_at,
                       ST_Y(dp.current_location::geometry) AS lat,
                       ST_X(dp.current_location::geometry) AS lng
                FROM delivery_persons dp
                JOIN users u ON u.id = dp.user_id
                ORDER BY u.is_active DESC, dp.is_available DESC, u.name
                """
            )
        )
    ).mappings().all()

    active_orders = (
        await db.execute(
            select(Order).where(
                Order.delivery_person_id.is_not(None),
                Order.status.notin_(("delivered", "cancelled", "delivery_failed")),
            )
        )
    ).scalars().all()
    orders_by_courier: dict[str, list[Order]] = {}
    for order in active_orders:
        orders_by_courier.setdefault(str(order.delivery_person_id), []).append(order)

    couriers = []
    available = busy = offline = 0
    for row in courier_rows:
        count = await active_service_count(db, row["id"])
        if not row["is_active"] or not row["is_available"]:
            state = "offline"
            offline += 1
        elif count >= max_services:
            state = "busy"
            busy += 1
        else:
            state = "available"
            available += 1
        current = orders_by_courier.get(str(row["id"]), [])
        couriers.append(
            {
                "id": str(row["id"]),
                "name": row["name"] or row["email"],
                "phone": row["phone"],
                "is_active": bool(row["is_active"]),
                "is_available": bool(row["is_available"]),
                "state": state,
                "state_label": {
                    "available": "Disponible",
                    "busy": "Sin cupo",
                    "offline": "Desconectado",
                }[state],
                "vehicle_type": row["vehicle_type"],
                "active_services": count,
                "max_services": max_services,
                "warn_services": warn_services,
                "last_seen_at": (
                    row["last_seen_at"].isoformat()
                    if row["last_seen_at"]
                    else (row["updated_at"].isoformat() if row["updated_at"] else None)
                ),
                "lat": float(row["lat"]) if row["lat"] is not None else None,
                "lng": float(row["lng"]) if row["lng"] is not None else None,
                "current_orders": [
                    {
                        "id": str(order.id),
                        "code": str(order.id)[:8],
                        "status": order.status,
                        "status_label": STATUS_LABELS.get(order.status, order.status),
                        "parent_order_id": (
                            str(order.parent_order_id)
                            if order.parent_order_id
                            else None
                        ),
                    }
                    for order in current
                ],
            }
        )

    waiting_rows = (
        await db.execute(
            text(
                """
                SELECT o.id, o.status, o.total, o.delivery_address, o.placed_at,
                       o.ready_at, o.scheduled_for, o.parent_order_id,
                       ST_Y(o.delivery_location::geometry) AS lat,
                       ST_X(o.delivery_location::geometry) AS lng,
                       r.name AS restaurant_name, r.address AS restaurant_address,
                       ST_Y(r.location::geometry) AS restaurant_lat,
                       ST_X(r.location::geometry) AS restaurant_lng
                FROM orders o
                JOIN restaurants r ON r.id = o.restaurant_id
                WHERE o.delivery_mode = 'platform'
                  AND o.admin_delivery = false
                  AND o.delivery_person_id IS NULL
                  AND o.status IN ('preparing', 'ready', 'awaiting_courier')
                  AND o.delivery_location IS NOT NULL
                  AND r.location IS NOT NULL
                  AND (o.scheduled_for IS NULL OR o.scheduled_for <= now() + interval '60 minutes')
                ORDER BY o.ready_at NULLS LAST, o.placed_at
                """
            )
        )
    ).mappings().all()

    now = datetime.now(timezone.utc)
    all_waiting = []
    for row in waiting_rows:
        pickup_distance = _haversine_km(
            row["restaurant_lat"],
            row["restaurant_lng"],
            row["lat"],
            row["lng"],
        )
        placed_at = row["placed_at"]
        all_waiting.append(
            {
                "id": str(row["id"]),
                "code": str(row["id"])[:8],
                "parent_order_id": (
                    str(row["parent_order_id"])
                    if row["parent_order_id"]
                    else None
                ),
                "status": row["status"],
                "status_label": STATUS_LABELS.get(row["status"], row["status"]),
                "total": _money(row["total"]),
                "delivery_address": row["delivery_address"],
                "restaurant_name": row["restaurant_name"],
                "restaurant_address": row["restaurant_address"],
                "restaurant_lat": float(row["restaurant_lat"]) if row["restaurant_lat"] is not None else None,
                "restaurant_lng": float(row["restaurant_lng"]) if row["restaurant_lng"] is not None else None,
                "delivery_lat": float(row["lat"]) if row["lat"] is not None else None,
                "delivery_lng": float(row["lng"]) if row["lng"] is not None else None,
                "pickup_distance_km": round(pickup_distance, 2),
                "placed_at": placed_at.isoformat() if placed_at else None,
                "ready_at": row["ready_at"].isoformat() if row["ready_at"] else None,
                "scheduled_for": row["scheduled_for"].isoformat() if row["scheduled_for"] else None,
                "minutes_waiting": (
                    int((now - placed_at).total_seconds() // 60) if placed_at else 0
                ),
            }
        )

    # Los subpedidos de un mismo pedido padre se muestran y asignan como una unidad.
    waiting_orders = [
        row for row in all_waiting if not row.get("parent_order_id")
    ]
    grouped_children: dict[str, list[dict]] = {}
    for row in all_waiting:
        parent_id = row.get("parent_order_id")
        if parent_id:
            grouped_children.setdefault(parent_id, []).append(row)
    waiting_groups = []
    for parent_id, children in grouped_children.items():
        children.sort(key=lambda item: item.get("placed_at") or "")
        statuses = {child["status"] for child in children}
        if statuses == {"ready"}:
            group_status, group_status_label = "ready", "Listo"
        elif "preparing" in statuses and "ready" in statuses:
            group_status, group_status_label = "preparing", "Preparando / listo"
        elif "preparing" in statuses:
            group_status, group_status_label = "preparing", "Preparando"
        else:
            group_status = children[0]["status"]
            group_status_label = children[0]["status_label"]
        waiting_groups.append(
            {
                "group_id": parent_id,
                "code": parent_id[:8],
                "order_count": len(children),
                "status": group_status,
                "status_label": group_status_label,
                "total": _money(
                    sum(float(child["total"] or 0) for child in children)
                ),
                "delivery_address": children[0]["delivery_address"],
                "delivery_lat": children[0]["delivery_lat"],
                "delivery_lng": children[0]["delivery_lng"],
                "pickup_distance_km": round(
                    min(float(child["pickup_distance_km"] or 0) for child in children),
                    2,
                ),
                "placed_at": children[0]["placed_at"],
                "ready_at": next(
                    (child["ready_at"] for child in children if child["ready_at"]),
                    None,
                ),
                "scheduled_for": next(
                    (
                        child["scheduled_for"]
                        for child in children
                        if child["scheduled_for"]
                    ),
                    None,
                ),
                "minutes_waiting": max(
                    int(child["minutes_waiting"] or 0) for child in children
                ),
                "businesses": [
                    {
                        "order_id": child["id"],
                        "code": child["code"],
                        "restaurant_name": child["restaurant_name"],
                        "restaurant_address": child["restaurant_address"],
                        "restaurant_lat": child["restaurant_lat"],
                        "restaurant_lng": child["restaurant_lng"],
                        "status": child["status"],
                        "status_label": child["status_label"],
                        "total": child["total"],
                        "placed_at": child["placed_at"],
                        "ready_at": child["ready_at"],
                    }
                    for child in children
                ],
            }
        )
    waiting_groups.sort(key=lambda group: (-group["minutes_waiting"], group["total"]))

    groups = []
    remaining = list(waiting_orders)
    while remaining:
        seed = remaining.pop(0)
        group = [seed]
        for candidate in list(remaining):
            if len(group) >= max_group:
                break
            close_delivery = any(
                _haversine_km(
                    candidate["delivery_lat"],
                    candidate["delivery_lng"],
                    member["delivery_lat"],
                    member["delivery_lng"],
                )
                <= radius_km
                for member in group
            )
            close_pickup = any(
                _haversine_km(
                    candidate["restaurant_lat"],
                    candidate["restaurant_lng"],
                    member["restaurant_lat"],
                    member["restaurant_lng"],
                )
                <= radius_km * 1.5
                for member in group
            )
            if close_delivery and close_pickup:
                group.append(candidate)
                remaining.remove(candidate)
        if len(group) >= 2:
            route = _route_for_group(group)
            groups.append(
                {
                    "orders": group,
                    "order_count": len(group),
                    "total_km": route["total_km"],
                    "stops": route["stops"],
                    "courier_slots_needed": len(group),
                }
            )

    groups.sort(key=lambda group: (-group["order_count"], group["total_km"]))
    return {
        "generated_at": now.isoformat(),
        "settings": {
            "batch_radius_km": radius_km,
            "max_group_orders": max_group,
            "max_services": max_services,
            "warn_services": warn_services,
            "auto_group_enabled": auto_group_enabled,
        },
        "couriers": {
            "total": len(couriers),
            "available": available,
            "busy": busy,
            "offline": offline,
            "rows": couriers,
        },
        "waiting_orders": waiting_orders,
        "waiting_groups": waiting_groups,
        "groups": groups,
        "alert": (
            "No hay ningún repartidor disponible ahora."
            if available == 0
            else None
        ),
    }
