"""Recordatorios automáticos para calificar pedidos entregados."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import async_session
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.review import Review
from app.models.user import User
from app.services.email_service import send_review_reminder_email
from app.services.order_service import get_int_setting, get_setting_value
from app.services.push_service import send_to_user

logger = logging.getLogger(__name__)

LOOP_INTERVAL_SECONDS = 10 * 60
MAX_PER_RUN = 100


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def send_review_reminders(
    db: AsyncSession, now: datetime | None = None
) -> dict:
    now = _aware(now)
    stats = {"sent": 0, "push": 0, "email": 0, "skipped": 0}
    enabled = (
        await get_setting_value(db, "REVIEW_REMINDER_ENABLED", "true")
    ).strip().lower() == "true"
    if not enabled:
        return stats
    delay_min = max(
        await get_int_setting(db, "REVIEW_REMINDER_DELAY_MIN", 120), 1
    )
    cutoff = now - timedelta(minutes=delay_min)

    orders = list(
        (
            await db.execute(
                select(Order)
                .where(
                    Order.status == "delivered",
                    Order.review_requested_at.is_(None),
                    Order.delivered_at.is_not(None),
                    Order.delivered_at <= cutoff,
                    ~exists(
                        select(Review.id).where(Review.order_id == Order.id)
                    ),
                )
                .order_by(Order.delivered_at.asc())
                .limit(MAX_PER_RUN)
            )
        ).scalars().all()
    )
    if not orders:
        return stats

    base_url = (
        await get_setting_value(db, "APP_PUBLIC_URL", settings.APP_URL) or ""
    ).rstrip("/")

    for order in orders:
        user = await db.get(User, order.user_id) if order.user_id else None
        restaurant = (
            await db.get(Restaurant, order.restaurant_id)
            if order.restaurant_id
            else None
        )
        business_name = restaurant.name if restaurant else "TuPedidoJR"
        review_path = f"/web/orders/{order.id}#reviewSection"
        review_url = f"{base_url}{review_path}" if base_url else review_path
        title = "¿Cómo estuvo tu pedido?"
        body = f"Califica a {business_name} y cuéntanos cómo te fue."
        data = {
            "type": "review_reminder",
            "order_id": str(order.id),
            "url": review_path,
        }

        channel = None
        if user and user.is_active:
            push_stats = await send_to_user(
                db, user.id, title, body, data, "amber"
            )
            if int((push_stats or {}).get("sent") or 0) > 0:
                channel = "push"
            elif (
                not user.is_guest
                and user.email
                and not user.email.lower().endswith("@guest.tupedidojr.com")
            ):
                sent, _detail = await send_review_reminder_email(
                    db,
                    user.email,
                    user.name or "",
                    business_name,
                    review_url,
                )
                if sent:
                    channel = "email"

        order.review_requested_at = now
        if channel:
            order.review_reminder_sent_at = now
            stats["sent"] += 1
            stats[channel] += 1
        else:
            stats["skipped"] += 1
        await db.commit()
    return stats


async def review_reminder_loop(
    interval_seconds: int = LOOP_INTERVAL_SECONDS,
) -> None:
    while True:
        try:
            async with async_session() as db:
                await send_review_reminders(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("No se pudieron procesar los recordatorios de reseña")
        await asyncio.sleep(interval_seconds)
