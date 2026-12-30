"""Alertas automáticas cuando un pedido tarda más de lo prometido."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import async_session
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.restaurant_user import RestaurantUser
from app.services.order_service import get_int_setting
from app.services.push_service import send_to_user
from app.services.restaurant_access import ORDER_ROLES
from app.services.route_service import route_info

logger = logging.getLogger(__name__)

LOOP_INTERVAL_SECONDS = 120


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _new_eta_minutes(db: AsyncSession, order: Order) -> int:
    """Nueva hora estimada desde ahora hasta la entrega del cliente."""
    if order.delivery_person_id:
        try:
            row = (
                await db.execute(
                    text(
                        "SELECT "
                        "ST_Y(dp.current_location::geometry) AS dlat, "
                        "ST_X(dp.current_location::geometry) AS dlng, "
                        "ST_Y(o.delivery_location::geometry) AS olat, "
                        "ST_X(o.delivery_location::geometry) AS olng "
                        "FROM delivery_persons dp, orders o "
                        "WHERE dp.id = :dp AND o.id = :oid"
                    ),
                    {"dp": order.delivery_person_id, "oid": order.id},
                )
            ).mappings().first()
            if (
                row
                and row["dlat"] is not None
                and row["dlng"] is not None
                and row["olat"] is not None
                and row["olng"] is not None
            ):
                _distance, duration_min, _source = await route_info(
                    db,
                    float(row["dlat"]),
                    float(row["dlng"]),
                    float(row["olat"]),
                    float(row["olng"]),
                )
                return max(5, round(duration_min) + 2)
        except Exception:
            logger.debug("No se pudo calcular nueva ETA", exc_info=True)
        return 15
    return 30


async def _restaurant_recipients(
    db: AsyncSession, restaurant: Restaurant
) -> set:
    members = await db.execute(
        select(RestaurantUser.user_id).where(
            RestaurantUser.restaurant_id == restaurant.id,
            RestaurantUser.is_active.is_(True),
            RestaurantUser.role.in_(ORDER_ROLES),
        )
    )
    return {restaurant.owner_id, *members.scalars().all()}


async def send_delay_alerts(
    db: AsyncSession | None = None,
    now: datetime | None = None,
) -> int:
    """Avisa cliente, negocio y repartidor de pedidos que ya pasaron su hora."""
    owns_session = db is None
    session = db or async_session()
    try:
        now = _aware(now)
        enabled = (
            await _get_setting(session, "DELAY_ALERT_ENABLED", "true")
        ).lower() == "true"
        if not enabled:
            return 0
        grace_min = await get_int_setting(
            session, "DELAY_ALERT_GRACE_MIN", 10
        )
        default_eta = await get_int_setting(
            session, "DELIVERY_DEFAULT_ETA_MIN", 45
        )
        orders = list(
            (
                await session.execute(
                    select(Order)
                    .where(
                        Order.status.notin_(
                            ("delivered", "cancelled", "delivery_failed")
                        ),
                        Order.delivery_mode != "pickup",
                        Order.fulfillment_type != "pickup",
                        Order.delay_alert_at.is_(None),
                    )
                    .order_by(Order.created_at)
                )
            ).scalars().all()
        )

        services: dict[str, list[Order]] = {}
        for order in orders:
            key = (
                f"g:{order.parent_order_id}"
                if order.parent_order_id
                else f"o:{order.id}"
            )
            services.setdefault(key, []).append(order)

        due: list[tuple[list[Order], Order, int]] = []
        for grouped in services.values():
            rep = grouped[0]
            base = _aware(rep.scheduled_for or rep.placed_at)
            if base is None:
                continue
            estimated = max(1, int(rep.estimated_delivery_min or default_eta))
            promised = base + timedelta(minutes=estimated)
            if now < promised + timedelta(minutes=grace_min):
                continue
            new_eta = await _new_eta_minutes(session, rep)
            for order in grouped:
                order.delay_alert_at = now
            due.append((grouped, rep, new_eta))

        if not due:
            return 0
        await session.commit()

        alerted = 0
        for grouped, rep, new_eta in due:
            if rep.parent_order_id:
                label = f"pedido múltiple #{str(rep.parent_order_id)[:8]}"
            else:
                label = f"pedido #{str(rep.id)[:8]}"
            await send_to_user(
                session,
                rep.user_id,
                "Tu pedido se retrasa",
                f"Tu {label} se retrasa. Nueva hora estimada: ~{new_eta} min.",
                {
                    "type": "order_delay",
                    "order_id": str(rep.id),
                    "eta_min": str(new_eta),
                },
                "amber",
            )

            notified_restaurants: set[str] = set()
            for order in grouped:
                rid = str(order.restaurant_id)
                if rid in notified_restaurants:
                    continue
                notified_restaurants.add(rid)
                restaurant = await session.get(Restaurant, order.restaurant_id)
                if not restaurant:
                    continue
                code = str(
                    order.parent_order_id or order.id
                )[:8].upper()
                for user_id in await _restaurant_recipients(session, restaurant):
                    if not user_id:
                        continue
                    await send_to_user(
                        session,
                        user_id,
                        "Pedido retrasado",
                        (
                            f"#{code}: el pedido se retrasa. "
                            f"Nueva hora estimada: ~{new_eta} min."
                        ),
                        {
                            "type": "order_delay_business",
                            "order_id": str(order.id),
                            "restaurant_id": rid,
                            "url": f"/web/restaurants/{rid}/orders",
                        },
                        "amber",
                    )

            if rep.delivery_person_id:
                courier = await session.get(
                    DeliveryPerson, rep.delivery_person_id
                )
                if courier:
                    await send_to_user(
                        session,
                        courier.user_id,
                        "Pedido retrasado",
                        (
                            f"#{label.split('#')[-1]}: el cliente espera. "
                            f"Nueva hora estimada: ~{new_eta} min."
                        ),
                        {
                            "type": "order_delay_courier",
                            "order_id": str(rep.id),
                        },
                        "amber",
                    )
            alerted += 1
        return alerted
    finally:
        if owns_session:
            await session.close()


async def _get_setting(db: AsyncSession, key: str, default: str) -> str:
    from app.services.order_service import get_setting_value

    return await get_setting_value(db, key, default)


async def delay_alert_loop(interval_seconds: int = LOOP_INTERVAL_SECONDS) -> None:
    while True:
        try:
            await send_delay_alerts()
        except Exception:
            logger.exception("No se pudieron enviar las alertas de demora")
        await asyncio.sleep(interval_seconds)
