"""Recordatorios de vencimiento y renovación de membresías."""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.db.session import async_session
from app.models.user import User
from app.models.user_membership import UserMembership
from app.services import membership_service
from app.services.email_service import send_membership_renewal_email
from app.services.order_service import get_setting_value
from app.services.push_service import send_to_user

logger = logging.getLogger(__name__)

LOOP_INTERVAL_SECONDS = 6 * 3600
MAX_PER_RUN = 200


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def send_membership_renewal_reminders(
    db: AsyncSession, now: datetime | None = None
) -> dict:
    now = _aware(now)
    stats = {"sent": 0, "push": 0, "email": 0, "skipped": 0}
    enabled = (
        await get_setting_value(
            db, "MEMBERSHIP_RENEWAL_REMINDER_ENABLED", "true"
        )
    ).strip().lower() == "true"
    if not enabled:
        return stats
    window_days = await membership_service.renewal_window_days(db)
    cutoff = now + timedelta(days=window_days)
    memberships = list(
        (
            await db.execute(
                select(UserMembership)
                .where(
                    UserMembership.status == "active",
                    UserMembership.starts_at.is_not(None),
                    UserMembership.ends_at.is_not(None),
                    UserMembership.starts_at <= now,
                    UserMembership.ends_at >= now,
                    UserMembership.ends_at <= cutoff,
                    UserMembership.renewal_reminder_sent_at.is_(None),
                )
                .options(selectinload(UserMembership.plan))
                .order_by(UserMembership.ends_at.asc())
                .limit(MAX_PER_RUN)
            )
        ).scalars().all()
    )
    if not memberships:
        return stats

    base_url = (
        await get_setting_value(db, "APP_PUBLIC_URL", settings.APP_URL) or ""
    ).rstrip("/")
    renewal_path = "/web/memberships"
    renewal_url = f"{base_url}{renewal_path}" if base_url else renewal_path

    for membership in memberships:
        user = await db.get(User, membership.user_id)
        if not user or not user.is_active:
            membership.renewal_reminder_sent_at = now
            stats["skipped"] += 1
            await db.commit()
            continue
        if await membership_service.scheduled_renewal(db, user.id):
            membership.renewal_reminder_sent_at = now
            stats["skipped"] += 1
            await db.commit()
            continue

        summary = await membership_service.membership_summary(db, user)
        plan = membership.plan
        plan_name = (plan.name if plan else None) or "tu membresía"
        ends_at = _aware(membership.ends_at)
        ends_local = ends_at.astimezone(membership_service.LOCAL_TZ)
        ends_label = ends_local.strftime("%d/%m/%Y")
        days_remaining = max(
            0, math.ceil((ends_at - now).total_seconds() / 86400)
        )
        remaining_deliveries = int(summary.get("deliveries_remaining") or 0)
        total_deliveries = int(summary.get("deliveries_total") or 0)
        used_deliveries = int(summary.get("deliveries_used") or 0)
        discount_percent = str(summary.get("discount_percent") or "0")
        discount_remaining = str(summary.get("discount_remaining") or "0.00")
        discount_used = str(summary.get("discount_used") or "0.00")
        discount_max = str(summary.get("max_discount_per_period") or "0.00")
        savings_total = str(summary.get("savings_total") or "0.00")
        savings_deliveries = str(summary.get("savings_deliveries") or "0.00")
        savings_discount = str(summary.get("savings_discount") or "0.00")
        price = f"{membership_service._money(membership.price_paid):.2f}"

        summary_lines = [
            (
                f"Envíos usados: {used_deliveries} de {total_deliveries} "
                f"(te quedan {remaining_deliveries} disponibles)."
            ),
            (
                f"Ahorro acumulado del periodo: ${savings_total} "
                f"(envíos cubiertos ${savings_deliveries}"
                + (
                    f" y {discount_percent}% aplicado ${savings_discount}"
                    if float(discount_percent or 0) > 0
                    else ""
                )
                + ")."
            ),
        ]
        if float(discount_percent or 0) > 0:
            summary_lines.insert(
                1,
                (
                    f"Descuento del {discount_percent}%: has usado "
                    f"${discount_used} de ${discount_max} "
                    f"(te quedan ${discount_remaining} en este periodo)."
                ),
            )

        title = "Tu membresía está por vencer"
        body = (
            f"Tu {plan_name} vence en {days_remaining} día(s). "
            f"Te quedan {remaining_deliveries} envíos y has ahorrado ${savings_total}. "
            f"Renuévala por ${price}."
        )
        data = {
            "type": "membership_renewal",
            "membership_id": str(membership.id),
            "url": renewal_path,
        }
        channel_sent = False
        push_stats = await send_to_user(
            db, user.id, title, body, data, "amber"
        )
        if int((push_stats or {}).get("sent") or 0) > 0:
            channel_sent = True
            stats["push"] += 1
        if (
            not user.is_guest
            and user.email
            and not user.email.lower().endswith("@guest.tupedidojr.com")
        ):
            sent, _detail = await send_membership_renewal_email(
                db,
                user.email,
                user.name or "",
                plan_name,
                ends_label,
                summary_lines,
                renewal_url,
            )
            if sent:
                channel_sent = True
                stats["email"] += 1

        membership.renewal_reminder_sent_at = now
        if channel_sent:
            stats["sent"] += 1
        else:
            stats["skipped"] += 1
        await db.commit()
    return stats


async def membership_renewal_loop(
    interval_seconds: int = LOOP_INTERVAL_SECONDS,
) -> None:
    while True:
        try:
            async with async_session() as db:
                await send_membership_renewal_reminders(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("No se pudieron enviar los avisos de membresía")
        await asyncio.sleep(interval_seconds)
