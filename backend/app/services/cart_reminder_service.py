"""Recordatorios automáticos de carrito abandonado y limpieza de carritos viejos."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import async_session
from app.models.analytics_event import AnalyticsEvent
from app.models.anonymous_cart import AnonymousCart
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.email_service import send_abandoned_cart_email
from app.services.order_service import get_int_setting, get_setting_value
from app.services.push_service import send_to_user
from app.services.whatsapp_service import (
    WhatsAppError,
    send_cart_reminder as send_whatsapp_cart_reminder,
)

logger = logging.getLogger(__name__)

LOOP_INTERVAL_SECONDS = 10 * 60
MAX_PER_RUN = 200


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _item_count(payload) -> int:
    count = 0
    for item in payload or []:
        if not isinstance(item, dict):
            continue
        try:
            quantity = int(item.get("quantity") or 1)
        except (TypeError, ValueError):
            quantity = 1
        count += max(quantity, 1)
    return count


async def cleanup_old_carts(
    db: AsyncSession,
    now: datetime | None = None,
    days: int | None = None,
) -> int:
    now = _aware(now)
    if days is None:
        days = await get_int_setting(db, "CART_REMINDER_CLEANUP_DAYS", 30)
    if days <= 0:
        return 0
    cutoff = now - timedelta(days=days)
    result = await db.execute(
        delete(AnonymousCart).where(AnonymousCart.updated_at < cutoff)
    )
    await db.commit()
    return int(result.rowcount or 0)


async def send_cart_reminders(
    db: AsyncSession, now: datetime | None = None
) -> dict:
    """Envía un recordatorio por carrito abandonado según el canal disponible."""
    now = _aware(now)
    stats = {
        "sent": 0,
        "push": 0,
        "email": 0,
        "whatsapp": 0,
        "skipped": 0,
        "cleaned": 0,
    }
    stats["cleaned"] = await cleanup_old_carts(db, now)
    enabled = (
        await get_setting_value(db, "CART_REMINDERS_ENABLED", "true")
    ).strip().lower() == "true"
    if not enabled:
        return stats

    idle_min = max(
        await get_int_setting(db, "CART_REMINDER_IDLE_MIN", 45), 1
    )
    max_hours = max(
        await get_int_setting(db, "CART_REMINDER_MAX_HOURS", 24), 1
    )
    window_start = now - timedelta(minutes=idle_min)
    window_end = now - timedelta(hours=max_hours)

    candidates = list(
        (
            await db.execute(
                select(AnonymousCart)
                .where(
                    AnonymousCart.reminder_sent_at.is_(None),
                    AnonymousCart.updated_at <= window_start,
                    AnonymousCart.updated_at >= window_end,
                )
                .order_by(AnonymousCart.updated_at.asc())
                .limit(MAX_PER_RUN)
            )
        ).scalars().all()
    )
    if not candidates:
        return stats

    base_url = (
        await get_setting_value(db, "APP_PUBLIC_URL", settings.APP_URL) or ""
    ).rstrip("/")

    for cart in candidates:
        items = [
            item for item in (cart.payload or []) if isinstance(item, dict)
        ]
        if not items:
            stats["skipped"] += 1
            continue
        user = await db.get(User, cart.user_id) if cart.user_id else None
        restaurant = (
            await db.get(Restaurant, cart.restaurant_id)
            if cart.restaurant_id
            else None
        )
        business_name = restaurant.name if restaurant else "TuPedidoJR"
        count = _item_count(items)
        recovery_path = f"/web/cart?carrito={cart.token}"
        recovery_url = f"{base_url}{recovery_path}" if base_url else recovery_path
        title = "¿Dejaste tu carrito?"
        product_label = "producto" if count == 1 else "productos"
        body = (
            f"Tienes {count} {product_label} esperando en {business_name}. "
            "Completa tu pedido."
        )
        data = {
            "type": "cart_reminder",
            "cart_token": cart.token,
            "url": recovery_path,
        }

        channel = None
        push_sent = False
        if user and user.is_active:
            stats_push = await send_to_user(
                db, user.id, title, body, data, "amber"
            )
            if int((stats_push or {}).get("sent") or 0) > 0:
                push_sent = True
                channel = "push"

        if (
            not push_sent
            and user
            and not user.is_guest
            and user.is_active
            and user.email
            and not user.email.lower().endswith("@guest.tupedidojr.com")
        ):
            sent, _detail = await send_abandoned_cart_email(
                db,
                user.email,
                user.name or "",
                business_name,
                count,
                recovery_url,
            )
            if sent:
                channel = "email"

        if (
            channel is None
            and (not user or user.is_guest)
            and cart.phone
            and cart.phone_verified
            and cart.whatsapp_opt_in
        ):
            try:
                message_id = await send_whatsapp_cart_reminder(
                    db,
                    cart.phone,
                    user.name if user else "",
                    business_name,
                    recovery_url,
                )
                if message_id:
                    channel = "whatsapp"
            except WhatsAppError as exc:
                logger.warning(
                    "No se pudo enviar recordatorio de carrito por WhatsApp: %s",
                    exc.message,
                )
            except Exception:
                logger.exception(
                    "Error enviando recordatorio de carrito por WhatsApp"
                )

        if channel:
            cart.reminder_sent_at = now
            cart.reminder_channel = channel
            try:
                db.add(
                    AnalyticsEvent(
                        restaurant_id=cart.restaurant_id,
                        user_id=cart.user_id,
                        event_type="cart_reminder_sent",
                        path="/web/cart",
                        event_data={"channel": channel},
                    )
                )
            except Exception:
                pass
            stats["sent"] += 1
            stats[channel] += 1
            await db.commit()
        else:
            stats["skipped"] += 1
    return stats


async def cart_reminder_loop(
    interval_seconds: int = LOOP_INTERVAL_SECONDS,
) -> None:
    while True:
        try:
            async with async_session() as db:
                await send_cart_reminders(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("No se pudieron procesar los recordatorios de carrito")
        await asyncio.sleep(interval_seconds)
