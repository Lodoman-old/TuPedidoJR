"""Operación de reparto agrupada para pedidos multinegocio."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.user import User
from app.services.courier_limits import ensure_can_accept
from app.services.loyalty_service import award_on_delivery
from app.services.multi_order_service import derive_group_status
from app.services.push_service import schedule_courier_assigned, schedule_order_status
from app.services.route_service import haversine_km


def _ws_manager():
    from app.main import ws_manager
    return ws_manager


async def _courier(db: AsyncSession, current_user: User) -> DeliveryPerson:
    dp = await db.scalar(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    if not dp:
        raise HTTPException(status_code=403, detail="No eres repartidor")
    return dp


async def _group_children(db: AsyncSession, group_id):
    return list(
        (
            await db.execute(
                select(Order)
                .where(Order.parent_order_id == group_id)
                .options(selectinload(Order.items))
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )


def _payable(group: OrderGroup) -> bool:
    if group.payment_method == "cash":
        return True
    return group.payment_method == "transfer" and group.payment_status == "approved"


def _available_group(group: OrderGroup, active: list[Order]) -> bool:
    if not _payable(group):
        return False
    if group.status in ("cancelled", "delivered", "delivery_failed"):
        return False
    if not active:
        return False
    if any(order.delivery_person_id for order in active):
        return False
    return all(order.status in ("preparing", "ready") for order in active)


async def _restaurant_map(db: AsyncSession, orders: list[Order]) -> dict:
    ids = list({order.restaurant_id for order in orders})
    if not ids:
        return {}
    rows = await db.execute(
        text("""
            SELECT id, name,
                   ST_Y(location::geometry) AS lat,
                   ST_X(location::geometry) AS lng
            FROM restaurants WHERE id = ANY(:ids)
        """),
        {"ids": ids},
    )
    return {row["id"]: row for row in rows.mappings().all()}


def _serialize_group(
    group: OrderGroup,
    active: list[Order],
    restaurants: dict,
    origin_lat: float | None,
    origin_lng: float | None,
) -> dict:
    businesses = []
    min_distance = None
    for order in active:
        restaurant = restaurants.get(order.restaurant_id) or {}
        distance = None
        if (
            origin_lat is not None
            and origin_lng is not None
            and restaurant.get("lat") is not None
            and restaurant.get("lng") is not None
        ):
            distance = round(
                haversine_km(
                    origin_lat,
                    origin_lng,
                    float(restaurant["lat"]),
                    float(restaurant["lng"]),
                ),
                2,
            )
            if min_distance is None or distance < min_distance:
                min_distance = distance
        businesses.append({
            "order_id": str(order.id),
            "restaurant_id": str(order.restaurant_id),
            "restaurant_name": restaurant.get("name") or "Negocio",
            "status": order.status,
            "delivery_fee": str(order.delivery_fee or 0),
            "delivery_earnings": str(order.delivery_earnings or 0),
            "items_count": len(order.items or []),
            "distance_km": distance,
        })
    return {
        "group_id": str(group.id),
        "status": group.status,
        "payment_method": group.payment_method,
        "payment_status": group.payment_status,
        "total": str(group.total or 0),
        "delivery_total": str(group.delivery_total or 0),
        "tip_amount": str(group.tip_amount or 0),
        "surcharge_label": group.surcharge_label,
        "surcharge_total": str(group.surcharge_total or 0),
        "surcharge_courier": str(group.surcharge_courier or 0),
        "surcharge_platform": str(group.surcharge_platform or 0),
        "delivery_earnings_total": str(
            sum((Decimal(o.delivery_earnings or 0) for o in active), Decimal("0"))
        ),
        "delivery_address": group.delivery_address,
        "distance_km": min_distance,
        "eta_min": (
            max(1, int((min_distance / 25.0) * 60))
            if min_distance is not None
            else None
        ),
        "placed_at": group.placed_at.isoformat() if group.placed_at else None,
        "businesses": businesses,
    }


async def available_groups(
    db: AsyncSession,
    current_user: User,
    lat: float | None = None,
    lng: float | None = None,
) -> list[dict]:
    dp = await _courier(db, current_user)
    if not dp.is_available:
        return []
    origin_lat, origin_lng = lat, lng
    if origin_lat is None or origin_lng is None:
        loc = (
            await db.execute(
                text("""
                    SELECT ST_Y(current_location::geometry) AS lat,
                           ST_X(current_location::geometry) AS lng
                    FROM delivery_persons WHERE id = :id
                """),
                {"id": dp.id},
            )
        ).mappings().first()
        if loc and loc["lat"] is not None:
            origin_lat, origin_lng = float(loc["lat"]), float(loc["lng"])
    groups = list(
        (
            await db.execute(
                select(OrderGroup)
                .where(
                    OrderGroup.status.notin_(
                        ("cancelled", "delivered", "delivery_failed")
                    ),
                    or_(
                        OrderGroup.payment_method == "cash",
                        (
                            (OrderGroup.payment_method == "transfer")
                            & (OrderGroup.payment_status == "approved")
                        ),
                    ),
                )
                .options(selectinload(OrderGroup.orders))
                .order_by(OrderGroup.created_at.desc())
                .limit(80)
            )
        ).scalars().all()
    )
    results = []
    for group in groups:
        children = list(group.orders or [])
        active = [
            order
            for order in children
            if order.status not in ("cancelled", "delivery_failed")
        ]
        if not _available_group(group, active):
            continue
        restaurants = await _restaurant_map(db, active)
        results.append(
            _serialize_group(group, active, restaurants, origin_lat, origin_lng)
        )
    results.sort(key=lambda row: (row["distance_km"] is None, row["distance_km"] or 9999))
    return results


async def accept_group(
    db: AsyncSession, group_id, current_user: User
) -> dict:
    dp = await _courier(db, current_user)
    if not dp.is_available:
        raise HTTPException(status_code=400, detail="No estás disponible para repartir")
    group = await db.scalar(
        select(OrderGroup)
        .where(OrderGroup.id == group_id)
        .options(selectinload(OrderGroup.orders))
        .with_for_update()
    )
    if not group:
        raise HTTPException(status_code=404, detail="Pedido múltiple no encontrado")
    children = await _group_children(db, group.id)
    active = [
        order
        for order in children
        if order.status not in ("cancelled", "delivery_failed")
    ]
    if not _available_group(group, active):
        raise HTTPException(
            status_code=409,
            detail="El pedido múltiple ya no está disponible para reparto",
        )
    await ensure_can_accept(db, dp)
    now = datetime.now(timezone.utc)
    for order in active:
        if order.delivery_person_id:
            raise HTTPException(
                status_code=409, detail="Uno de los pedidos ya fue tomado"
            )
        order.delivery_person_id = dp.id
        if order.status == "awaiting_courier":
            order.status = "preparing"
            if order.confirmed_at is None:
                order.confirmed_at = now
    dp.current_order_id = active[0].id
    group.status = derive_group_status(children)
    await db.commit()
    for order in active:
        schedule_courier_assigned(str(order.id))
    return {
        "ok": True,
        "group_id": str(group.id),
        "order_ids": [str(order.id) for order in active],
    }


async def deliver_group(
    db: AsyncSession,
    group_id,
    current_user: User,
    *,
    lat: float | None = None,
    lng: float | None = None,
) -> dict:
    dp = await _courier(db, current_user)
    group = await db.scalar(
        select(OrderGroup)
        .where(OrderGroup.id == group_id)
        .options(selectinload(OrderGroup.orders))
    )
    if not group:
        raise HTTPException(status_code=404, detail="Pedido múltiple no encontrado")
    children = await _group_children(db, group.id)
    active = [
        order
        for order in children
        if order.status not in ("cancelled", "delivery_failed")
    ]
    if not active:
        raise HTTPException(status_code=400, detail="El pedido múltiple no tiene subpedidos activos")
    if any(order.delivery_person_id != dp.id for order in active):
        raise HTTPException(
            status_code=403, detail="Este pedido múltiple no te pertenece completo"
        )
    pending_pickup = [
        order
        for order in active
        if order.status != "delivered" and order.status != "picked_up"
    ]
    if pending_pickup:
        raise HTTPException(
            status_code=400,
            detail="Recoge todos los pedidos del grupo antes de confirmar la entrega.",
        )
    to_deliver = [order for order in active if order.status != "delivered"]
    if to_deliver:
        from app.services.geofence_service import ensure_delivery_near_entity

        await ensure_delivery_near_entity(
            db,
            dp,
            "orders",
            to_deliver[0].id,
            lat=lat,
            lng=lng,
            label="la dirección de entrega del pedido múltiple",
        )
    now = datetime.now(timezone.utc)
    from app.services import recarga_service
    from app.services.cash_advance_service import settle_restaurant_advances_for_order
    from app.services.payout_service import credit_courier_for_order

    for order in to_deliver:
        order.status = "delivered"
        if order.delivered_at is None:
            order.delivered_at = now
        if order.courier_support_requested and (order.courier_support_fee or 0) > 0:
            order.restaurant_owes_platform = (
                order.restaurant_owes_platform or Decimal("0")
            ) + order.courier_support_fee
        await recarga_service.attach_courier(db, order, dp.id)
        await credit_courier_for_order(db, order)
        await settle_restaurant_advances_for_order(db, order)
        await award_on_delivery(db, order)
    if to_deliver:
        if group.payment_method == "cash":
            collected = Decimal(group.total or 0)
            earnings = sum(
                (Decimal(order.delivery_earnings or 0) for order in active),
                Decimal("0"),
            )
            debt = collected - earnings
            if debt > Decimal("0"):
                dp.pending_platform_debt = (
                    dp.pending_platform_debt or Decimal("0")
                ) + debt
        dp.total_deliveries = (dp.total_deliveries or 0) + 1
    remaining_order_id = await db.scalar(
        select(Order.id)
        .where(
            Order.delivery_person_id == dp.id,
            Order.parent_order_id.is_distinct_from(group.id),
            Order.status.notin_(("delivered", "cancelled", "delivery_failed")),
        )
        .order_by(Order.created_at.desc())
    )
    dp.current_order_id = remaining_order_id
    group.status = derive_group_status(children)
    await db.commit()
    for order in to_deliver:
        await _ws_manager().notify_order_status(str(order.id), "delivered")
        schedule_order_status(str(order.id), "delivered")
    return {
        "ok": True,
        "group_id": str(group.id),
        "delivered_order_ids": [str(order.id) for order in to_deliver],
    }
