"""Créditos de referidos: $10, uno por pedido, sin límite de referidos."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.order import Order
from app.models.user import User
from app.models.user_credit import UserCredit
from app.services.order_service import get_setting_value
from app.services.rounding import round_half_down


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


async def referral_config(db: AsyncSession) -> dict:
    mode = (await get_setting_value(db, "REFERRAL_REWARD_MODE", "credit")).strip().lower()
    try:
        amount = _money(await get_setting_value(db, "REFERRAL_CREDIT_AMOUNT", "10.0"))
    except Exception:
        amount = Decimal("10.00")
    try:
        max_per_order = _money(
            await get_setting_value(db, "REFERRAL_CREDIT_MAX_PER_ORDER", "10.0")
        )
    except Exception:
        max_per_order = Decimal("10.00")
    try:
        expires_days = int(
            await get_setting_value(db, "REFERRAL_CREDIT_EXPIRES_DAYS", "90")
        )
    except (TypeError, ValueError):
        expires_days = 90
    return {
        "mode": mode,
        "amount": max(amount, Decimal("0.00")),
        "max_per_order": max(max_per_order, Decimal("0.00")),
        "expires_days": max(expires_days, 1),
    }


async def _expire_old(db: AsyncSession) -> None:
    await db.execute(
        update(UserCredit)
        .where(
            UserCredit.status == "active",
            UserCredit.expires_at.is_not(None),
            UserCredit.expires_at < datetime.now(timezone.utc),
        )
        .values(status="expired")
    )


async def credit_balance(db: AsyncSession, user_id) -> Decimal:
    await _expire_old(db)
    total = await db.scalar(
        select(func.coalesce(func.sum(UserCredit.remaining_amount), 0)).where(
            UserCredit.user_id == user_id,
            UserCredit.status == "active",
            UserCredit.remaining_amount > 0,
        )
    )
    return _money(total)


async def available_credit(db: AsyncSession, user_id) -> Decimal:
    """Crédito de un solo uso por pedido: toma el primer crédito disponible."""
    config = await referral_config(db)
    if config["max_per_order"] <= 0:
        return Decimal("0.00")
    await _expire_old(db)
    credit = await db.scalar(
        select(UserCredit)
        .where(
            UserCredit.user_id == user_id,
            UserCredit.status == "active",
            UserCredit.remaining_amount > 0,
        )
        .order_by(UserCredit.expires_at.asc().nulls_last(), UserCredit.created_at)
        .limit(1)
    )
    if not credit:
        return Decimal("0.00")
    return min(_money(credit.remaining_amount), config["max_per_order"])


async def preview_credit(db: AsyncSession, user: User, cap: Decimal) -> Decimal:
    if user.is_guest:
        return Decimal("0.00")
    amount = await available_credit(db, user.id)
    return min(amount, max(_money(cap), Decimal("0.00")))


async def apply_credit(
    db: AsyncSession,
    user: User,
    order: Order,
    cap: Decimal,
) -> Decimal:
    """Reserva un crédito para el pedido. Devuelve el monto aplicado."""
    if user.is_guest or order.referral_credit_amount:
        return Decimal("0.00")
    config = await referral_config(db)
    if config["max_per_order"] <= 0:
        return Decimal("0.00")
    await _expire_old(db)
    credit = await db.scalar(
        select(UserCredit)
        .where(
            UserCredit.user_id == user.id,
            UserCredit.status == "active",
            UserCredit.remaining_amount > 0,
        )
        .order_by(UserCredit.expires_at.asc().nulls_last(), UserCredit.created_at)
        .with_for_update()
        .limit(1)
    )
    if not credit:
        return Decimal("0.00")
    amount = min(
        _money(credit.remaining_amount),
        config["max_per_order"],
        max(_money(cap), Decimal("0.00")),
    )
    if amount <= 0:
        return Decimal("0.00")
    credit.remaining_amount = _money(credit.remaining_amount) - amount
    if credit.remaining_amount <= 0:
        credit.remaining_amount = Decimal("0.00")
        credit.status = "used"
    credit.used_order_id = order.id
    return amount


async def restore_credit(db: AsyncSession, order: Order) -> Decimal:
    """Devuelve el crédito si el pedido se cancela."""
    if not order.referral_credit_amount:
        return Decimal("0.00")
    credit = await db.scalar(
        select(UserCredit).where(
            UserCredit.used_order_id == order.id,
            UserCredit.remaining_amount < UserCredit.amount,
        )
    )
    if credit:
        credit.remaining_amount = min(
            _money(credit.remaining_amount) + _money(order.referral_credit_amount),
            _money(credit.amount),
        )
        if credit.remaining_amount > 0:
            credit.status = "active"
        credit.used_order_id = None
        return _money(order.referral_credit_amount)

    # Respaldo: si no se encuentra el crédito original, se crea uno nuevo.
    config = await referral_config(db)
    db.add(
        UserCredit(
            user_id=order.user_id,
            amount=_money(order.referral_credit_amount),
            remaining_amount=_money(order.referral_credit_amount),
            kind="referral_restore",
            status="active",
            expires_at=datetime.now(timezone.utc)
            + timedelta(days=config["expires_days"]),
            notes=f"Restaurado por cancelación del pedido {order.id}",
        )
    )
    return _money(order.referral_credit_amount)


async def award_referral_credits(db: AsyncSession, user: User) -> bool:
    """Otorga el crédito a ambos cuando el referido completa su primer pedido."""
    config = await referral_config(db)
    if config["mode"] != "credit" or config["amount"] <= 0:
        return False
    if user.is_guest or not user.referred_by or user.referral_bonus_awarded:
        return False
    expires_at = datetime.now(timezone.utc) + timedelta(days=config["expires_days"])
    amount = config["amount"]
    db.add(
        UserCredit(
            user_id=user.id,
            amount=amount,
            remaining_amount=amount,
            kind="referral_referee",
            status="active",
            expires_at=expires_at,
            notes="Crédito por registrarte con un código de referido",
        )
    )
    referrer = await db.get(User, user.referred_by)
    if referrer:
        db.add(
            UserCredit(
                user_id=referrer.id,
                amount=amount,
                remaining_amount=amount,
                kind="referral_referrer",
                status="active",
                expires_at=expires_at,
                notes=f"Crédito por invitar a {user.name}",
            )
        )
    user.referral_bonus_awarded = True
    return True


async def referral_summary(db: AsyncSession, user: User) -> dict:
    await _expire_old(db)
    if not user.referral_code:
        user.referral_code = uuid.uuid4().hex[:8].upper()
        await db.commit()
    balance = await credit_balance(db, user.id)
    referrals = await db.scalar(
        select(func.count(User.id)).where(User.referred_by == user.id)
    )
    credits = (
        await db.execute(
            select(UserCredit)
            .where(UserCredit.user_id == user.id)
            .order_by(UserCredit.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    base = settings.APP_URL.rstrip("/")
    return {
        "referral_code": user.referral_code,
        "referral_link": (
            f"{base}/web/register?ref={user.referral_code}"
            if user.referral_code
            else None
        ),
        "credit_balance": str(balance),
        "referrals_count": int(referrals or 0),
        "credits": [
            {
                "id": str(credit.id),
                "amount": str(_money(credit.amount)),
                "remaining_amount": str(_money(credit.remaining_amount)),
                "kind": credit.kind,
                "status": credit.status,
                "expires_at": credit.expires_at.isoformat()
                if credit.expires_at
                else None,
                "created_at": credit.created_at.isoformat()
                if credit.created_at
                else None,
            }
            for credit in credits
        ],
    }
