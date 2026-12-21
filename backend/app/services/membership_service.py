"""Membresías de envío: compra, activación y uso en pedidos."""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.membership_plan import MembershipPlan
from app.models.order import Order
from app.models.user import User
from app.models.user_membership import MembershipDeliveryUse, UserMembership
from app.services.order_service import get_int_setting
from app.services.receipt_validation_service import (
    TRANSFER,
    create_and_validate,
)
from app.services.rounding import round_half_down

logger = logging.getLogger(__name__)
LOCAL_TZ = ZoneInfo("America/Mexico_City")
ACTIVE_STATUSES = ("pending_payment", "pending_review")


def today_local() -> date:
    return datetime.now(LOCAL_TZ).date()


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


async def active_membership(db: AsyncSession, user_id) -> UserMembership | None:
    now = datetime.now(timezone.utc)
    return await db.scalar(
        select(UserMembership)
        .where(
            UserMembership.user_id == user_id,
            UserMembership.status == "active",
            UserMembership.starts_at.is_not(None),
            UserMembership.ends_at.is_not(None),
            UserMembership.starts_at <= now,
            UserMembership.ends_at >= now,
        )
        .order_by(UserMembership.ends_at.desc())
        .limit(1)
    )


async def percent_discount_used(
    db: AsyncSession, membership: UserMembership
) -> Decimal:
    """Descuento porcentual ya aplicado en el periodo vigente de la membresía."""
    conditions = [MembershipDeliveryUse.membership_id == membership.id]
    if membership.starts_at is not None:
        conditions.append(Order.placed_at >= membership.starts_at)
    value = await db.scalar(
        select(
            func.coalesce(
                func.sum(Order.membership_discount - MembershipDeliveryUse.amount),
                Decimal("0.00"),
            )
        )
        .select_from(MembershipDeliveryUse)
        .join(Order, Order.id == MembershipDeliveryUse.order_id)
        .where(*conditions)
    )
    return max(_money(value or 0), Decimal("0.00"))


async def renewal_window_days(db: AsyncSession) -> int:
    return max(await get_int_setting(db, "MEMBERSHIP_RENEWAL_WINDOW_DAYS", 3), 1)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def within_renewal_window(
    membership: UserMembership, now: datetime, window_days: int
) -> bool:
    ends_at = _aware(membership.ends_at)
    if not ends_at or ends_at <= now:
        return False
    return ends_at - now <= timedelta(days=max(window_days, 1))


async def scheduled_renewal(
    db: AsyncSession, user_id
) -> UserMembership | None:
    now = datetime.now(timezone.utc)
    return await db.scalar(
        select(UserMembership)
        .where(
            UserMembership.user_id == user_id,
            or_(
                and_(
                    UserMembership.status == "active",
                    UserMembership.starts_at > now,
                ),
                and_(
                    UserMembership.status.in_(ACTIVE_STATUSES),
                    UserMembership.renewal_of_id.is_not(None),
                ),
            ),
        )
        .options(selectinload(UserMembership.plan))
        .order_by(UserMembership.created_at.desc())
        .limit(1)
    )


async def savings_for_membership(
    db: AsyncSession, membership_id
) -> tuple[Decimal, Decimal, Decimal]:
    """Devuelve (ahorro total, envíos cubiertos, 5% aplicado) de pedidos entregados."""
    rows = await db.execute(
        select(Order.membership_discount, MembershipDeliveryUse.amount)
        .outerjoin(
            MembershipDeliveryUse,
            MembershipDeliveryUse.order_id == Order.id,
        )
        .where(
            Order.membership_id == membership_id,
            Order.status == "delivered",
        )
    )
    total = Decimal("0.00")
    delivery = Decimal("0.00")
    for discount, covered in rows.all():
        total += _money(discount)
        delivery += _money(covered)
    delivery = min(delivery, total)
    return total, delivery, max(total - delivery, Decimal("0.00"))


async def preview_delivery(
    db: AsyncSession,
    user: User,
    subtotal: Decimal,
    delivery_fee: Decimal,
    distance_km: float | None,
    *,
    platform_delivery: bool,
) -> tuple[UserMembership | None, Decimal]:
    if user.is_guest or not platform_delivery:
        return None, Decimal("0.00")
    membership = await active_membership(db, user.id)
    if not membership or not membership.plan:
        return None, Decimal("0.00")
    plan = membership.plan
    if _money(delivery_fee) <= 0:
        return None, Decimal("0.00")
    if _money(subtotal) < _money(plan.min_order_amount):
        return None, Decimal("0.00")
    if (
        distance_km is not None
        and plan.max_distance_km is not None
        and Decimal(str(distance_km)) > Decimal(str(plan.max_distance_km))
    ):
        return None, Decimal("0.00")
    if int(membership.deliveries_used or 0) >= int(plan.free_deliveries or 0):
        return None, Decimal("0.00")
    used_today = await db.scalar(
        select(func.count(MembershipDeliveryUse.id)).where(
            MembershipDeliveryUse.membership_id == membership.id,
            MembershipDeliveryUse.used_on == today_local(),
        )
    )
    if int(used_today or 0) >= max(1, int(plan.max_per_day or 1)):
        return None, Decimal("0.00")
    covered = min(_money(delivery_fee), _money(plan.max_delivery_fee))
    if covered <= 0:
        return None, Decimal("0.00")
    percent = Decimal(str(plan.discount_percent or 0))
    cap = _money(plan.max_discount_per_period)
    if percent > 0 and cap > 0:
        extra = round_half_down(_money(subtotal) * percent / Decimal("100"))
        used = await percent_discount_used(db, membership)
        remaining = max(cap - used, Decimal("0.00"))
        covered += min(extra, remaining)
    return membership, covered


async def apply_delivery(
    db: AsyncSession,
    user: User,
    order: Order,
    subtotal: Decimal,
    delivery_fee: Decimal,
    distance_km: float | None,
    *,
    platform_delivery: bool,
) -> Decimal:
    membership, covered = await preview_delivery(
        db,
        user,
        subtotal,
        delivery_fee,
        distance_km,
        platform_delivery=platform_delivery,
    )
    if not membership or covered <= 0:
        return Decimal("0.00")
    delivery_covered = min(
        _money(delivery_fee), _money(membership.plan.max_delivery_fee)
    )
    used_on = today_local()
    membership.deliveries_used = int(membership.deliveries_used or 0) + 1
    membership.last_delivery_date = used_on
    order.membership_id = membership.id
    order.membership_discount = covered
    db.add(
        MembershipDeliveryUse(
            membership_id=membership.id,
            order_id=order.id,
            amount=delivery_covered,
            used_on=used_on,
        )
    )
    return covered


async def restore_delivery(db: AsyncSession, order: Order) -> Decimal:
    use = await db.scalar(
        select(MembershipDeliveryUse).where(
            MembershipDeliveryUse.order_id == order.id
        )
    )
    if not use:
        return Decimal("0.00")
    membership = await db.get(UserMembership, use.membership_id)
    if membership:
        membership.deliveries_used = max(
            0, int(membership.deliveries_used or 0) - 1
        )
        if membership.last_delivery_date == use.used_on:
            other = await db.scalar(
                select(MembershipDeliveryUse.id).where(
                    MembershipDeliveryUse.membership_id == membership.id,
                    MembershipDeliveryUse.used_on == use.used_on,
                    MembershipDeliveryUse.id != use.id,
                )
            )
            if not other:
                membership.last_delivery_date = None
    await db.delete(use)
    return _money(use.amount)


async def activate(db: AsyncSession, membership: UserMembership) -> None:
    now = datetime.now(timezone.utc)
    base_start = now
    if membership.renewal_of_id:
        previous = await db.get(UserMembership, membership.renewal_of_id)
        previous_end = _aware(previous.ends_at) if previous else None
        if previous_end and previous_end > now:
            base_start = previous_end
    period = int(membership.plan.period_days or 30) if membership.plan else 30
    membership.status = "active"
    membership.starts_at = base_start
    membership.ends_at = base_start + timedelta(days=period)
    membership.deliveries_used = 0
    membership.last_delivery_date = None
    membership.receipt_status = "approved"


async def purchase(
    db: AsyncSession,
    user: User,
    plan_id,
    proof_url: str,
) -> tuple[UserMembership, object | None]:
    from fastapi import HTTPException

    if user.is_guest:
        raise HTTPException(
            status_code=403,
            detail="Regístrate para contratar una membresía.",
        )
    plan = await db.get(MembershipPlan, plan_id)
    if not plan or not plan.is_active:
        raise HTTPException(status_code=404, detail="Plan no encontrado")
    if _money(plan.price) <= 0:
        raise HTTPException(status_code=400, detail="El plan no tiene precio válido")
    if (proof_url or "").strip() == "":
        raise HTTPException(status_code=400, detail="Sube tu comprobante de pago")
    now = datetime.now(timezone.utc)
    active = await active_membership(db, user.id)
    renewal_of_id = None
    if active:
        if active.plan_id != plan.id:
            raise HTTPException(
                status_code=409,
                detail="Solo puedes renovar tu plan actual antes de que venza.",
            )
        window_days = await renewal_window_days(db)
        if not within_renewal_window(active, now, window_days):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Tu membresía aún no está por vencer. "
                    f"Podrás renovarla hasta {window_days} días antes."
                ),
            )
        if await scheduled_renewal(db, user.id):
            raise HTTPException(
                status_code=409,
                detail="Ya tienes una renovación programada o en revisión.",
            )
        renewal_of_id = active.id
    else:
        pending = await db.scalar(
            select(UserMembership).where(
                UserMembership.user_id == user.id,
                UserMembership.status.in_(ACTIVE_STATUSES),
            )
        )
        if pending:
            raise HTTPException(
                status_code=409,
                detail="Ya tienes una membresía en proceso de pago.",
            )

    membership = UserMembership(
        user_id=user.id,
        plan_id=plan.id,
        status="pending_payment",
        price_paid=_money(plan.price),
        payment_method="transfer",
        proof_url=proof_url.strip(),
        receipt_status="pending",
        renewal_of_id=renewal_of_id,
    )
    membership.plan = plan
    db.add(membership)
    await db.flush()

    record = None
    try:
        record = await create_and_validate(
            db,
            "membership_payment",
            membership.id,
            membership.proof_url,
            TRANSFER,
            plan.price,
            datetime.now(timezone.utc),
        )
        membership.receipt_status = record.status
        if record.status in ("high", "preapproved"):
            await activate(db, membership)
        else:
            membership.status = "pending_review"
        await db.commit()
        await db.refresh(membership)
    except Exception as exc:
        logger.exception("No se pudo validar el pago de membresía %s", membership.id)
        membership.status = "pending_review"
        membership.receipt_status = "review"
        membership.notes = str(exc)[:500]
        await db.commit()
        await db.refresh(membership)
    return membership, record


async def sync_receipt(db: AsyncSession, record, approved: bool) -> UserMembership | None:
    membership = await db.scalar(
        select(UserMembership)
        .where(UserMembership.id == record.entity_id)
        .options(selectinload(UserMembership.plan))
    )
    if not membership:
        return None
    if approved:
        await activate(db, membership)
    else:
        membership.status = "rejected"
        membership.receipt_status = "rejected"
    await db.commit()
    await db.refresh(membership)
    return membership


async def membership_summary(db: AsyncSession, user: User) -> dict:
    now = datetime.now(timezone.utc)
    active = await active_membership(db, user.id)
    pending = await db.scalar(
        select(UserMembership)
        .where(
            UserMembership.user_id == user.id,
            UserMembership.status.in_(ACTIVE_STATUSES),
        )
        .order_by(UserMembership.created_at.desc())
        .limit(1)
    )
    latest = active or pending
    plan = latest.plan if latest else None
    renewal = await scheduled_renewal(db, user.id)
    renewal_plan = renewal.plan if renewal else None
    window_days = await renewal_window_days(db)
    remaining = None
    if active and plan:
        remaining = max(
            int(plan.free_deliveries or 0) - int(active.deliveries_used or 0),
            0,
        )
    used_today = 0
    discount_used = Decimal("0.00")
    discount_max = Decimal("0.00")
    discount_remaining = Decimal("0.00")
    savings_total = Decimal("0.00")
    savings_deliveries = Decimal("0.00")
    savings_discount = Decimal("0.00")
    if active:
        used_today = int(
            await db.scalar(
                select(func.count(MembershipDeliveryUse.id)).where(
                    MembershipDeliveryUse.membership_id == active.id,
                    MembershipDeliveryUse.used_on == today_local(),
                )
            )
            or 0
        )
        discount_used = await percent_discount_used(db, active)
        if plan:
            discount_max = _money(plan.max_discount_per_period)
            discount_remaining = max(
                discount_max - discount_used, Decimal("0.00")
            )
        savings_total, savings_deliveries, savings_discount = (
            await savings_for_membership(db, active.id)
        )
    max_per_day = int(plan.max_per_day or 1) if active and plan else 1
    ends_at = _aware(active.ends_at) if active else None
    days_remaining = None
    if ends_at:
        days_remaining = max(
            0, math.ceil((ends_at - now).total_seconds() / 86400)
        )
    renewal_info = None
    if renewal:
        renewal_info = {
            "id": str(renewal.id),
            "status": renewal.status,
            "receipt_status": renewal.receipt_status,
            "plan_name": renewal_plan.name if renewal_plan else None,
            "starts_at": renewal.starts_at.isoformat()
            if renewal.starts_at
            else None,
            "ends_at": renewal.ends_at.isoformat() if renewal.ends_at else None,
        }
    return {
        "has_active": bool(active),
        "status": latest.status if latest else "none",
        "plan_id": str(plan.id) if plan else None,
        "plan_name": plan.name if plan else None,
        "plan_price": str(plan.price) if plan else None,
        "ends_at": active.ends_at.isoformat() if active and active.ends_at else None,
        "deliveries_used": int(active.deliveries_used or 0) if active else 0,
        "deliveries_total": int(plan.free_deliveries or 0) if active and plan else 0,
        "deliveries_remaining": remaining,
        "discount_percent": str(plan.discount_percent or 0) if active and plan else "0",
        "max_discount_per_period": f"{discount_max:.2f}",
        "discount_used": f"{discount_used:.2f}",
        "discount_remaining": f"{discount_remaining:.2f}",
        "savings_total": f"{savings_total:.2f}",
        "savings_deliveries": f"{savings_deliveries:.2f}",
        "savings_discount": f"{savings_discount:.2f}",
        "can_renew_early": bool(
            active
            and not renewal
            and within_renewal_window(active, now, window_days)
        ),
        "renewal_window_days": window_days,
        "days_remaining": days_remaining,
        "renewal": renewal_info,
        "receipt_status": latest.receipt_status if latest else None,
        "can_use_today": bool(active) and used_today < max_per_day,
    }
