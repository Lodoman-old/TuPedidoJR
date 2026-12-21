"""Recargos temporales de reparto (lluvia, frío extremo, operativo).

Reglas:
- Monto fijo en pesos enteros, visible al cliente antes de confirmar.
- Reparto 70% repartidor / 30% plataforma, ambos en pesos enteros.
  El .5 exacto se redondea hacia abajo para el repartidor.
- Se cobra una sola vez por pedido, solo a pedidos nuevos con reparto de
  TuPedidoJR y que no sean programados.
- La membresía no lo cubre.
- Si el pedido se cancela antes de entregar, se reembolsa junto con el pedido.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.delivery_surcharge import DeliverySurcharge
from app.services.audit_service import log_action
from app.services.rounding import round_half_down

COURIER_PERCENT = Decimal("70")
PLATFORM_PERCENT = Decimal("30")
MAX_AMOUNT = 500
MIN_DURATION_MINUTES = 5
MAX_DURATION_MINUTES = 1440

REASON_PRESETS = {
    "rain": {"label": "Lluvia", "amount": 15, "duration_minutes": 120},
    "cold": {"label": "Frío extremo", "amount": 10, "duration_minutes": 180},
    "operational": {"label": "Operativo", "amount": 10, "duration_minutes": 60},
    "other": {"label": "Recargo", "amount": 10, "duration_minutes": 60},
}


def split_surcharge(amount) -> tuple[Decimal, Decimal, Decimal]:
    """Devuelve ``(total, repartidor, plataforma)`` en pesos enteros."""
    try:
        raw = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Monto de recargo inválido") from exc
    if raw != raw.to_integral_value():
        raise ValueError("El recargo debe ser un monto entero, sin centavos")
    total = round_half_down(raw)
    if total <= 0:
        raise ValueError("El reparto del recargo debe ser mayor a $0")
    if total > MAX_AMOUNT:
        raise ValueError(f"El recargo máximo es ${MAX_AMOUNT}")
    courier = round_half_down(total * COURIER_PERCENT / Decimal("100"))
    platform = total - courier
    return total, courier, platform


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def get_active_surcharge(
    db: AsyncSession, now: datetime | None = None
) -> DeliverySurcharge | None:
    now = _aware(now)
    return await db.scalar(
        select(DeliverySurcharge)
        .where(
            DeliverySurcharge.active.is_(True),
            DeliverySurcharge.starts_at <= now,
            or_(
                DeliverySurcharge.ends_at.is_(None),
                DeliverySurcharge.ends_at > now,
            ),
        )
        .order_by(DeliverySurcharge.created_at.desc())
        .limit(1)
    )


def surcharge_status(model: DeliverySurcharge, now: datetime | None = None) -> str:
    now = _aware(now)
    if not model.active:
        return "inactive"
    if model.ends_at is not None and _aware(model.ends_at) <= now:
        return "expired"
    return "active"


def serialize_surcharge(
    model: DeliverySurcharge, now: datetime | None = None
) -> dict:
    now = _aware(now)
    return {
        "id": str(model.id),
        "reason": model.reason,
        "label": model.label,
        "amount": f"{Decimal(model.amount or 0):.2f}",
        "courier_amount": f"{Decimal(model.courier_amount or 0):.2f}",
        "platform_amount": f"{Decimal(model.platform_amount or 0):.2f}",
        "starts_at": model.starts_at.isoformat() if model.starts_at else None,
        "ends_at": model.ends_at.isoformat() if model.ends_at else None,
        "active": surcharge_status(model, now) == "active",
        "status": surcharge_status(model, now),
        "notes": model.notes,
        "created_by": str(model.created_by) if model.created_by else None,
        "deactivated_at": (
            model.deactivated_at.isoformat() if model.deactivated_at else None
        ),
    }


def active_pricing_info(model: DeliverySurcharge | None) -> dict | None:
    if not model:
        return None
    return {
        "id": str(model.id),
        "reason": model.reason,
        "label": model.label,
        "amount": f"{Decimal(model.amount or 0):.2f}",
        "courier_amount": f"{Decimal(model.courier_amount or 0):.2f}",
        "platform_amount": f"{Decimal(model.platform_amount or 0):.2f}",
        "ends_at": model.ends_at.isoformat() if model.ends_at else None,
    }


async def activate_surcharge(
    db: AsyncSession,
    *,
    actor,
    reason: str,
    label: str | None,
    amount,
    duration_minutes,
    notes: str | None = None,
) -> DeliverySurcharge:
    reason = (reason or "other").strip().lower()
    if reason not in REASON_PRESETS:
        raise HTTPException(status_code=400, detail="Motivo de recargo inválido")
    try:
        total, courier, platform = split_surcharge(amount)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        duration = int(duration_minutes)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Duración inválida") from exc
    if duration < MIN_DURATION_MINUTES or duration > MAX_DURATION_MINUTES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"La duración debe estar entre {MIN_DURATION_MINUTES} y "
                f"{MAX_DURATION_MINUTES} minutos"
            ),
        )
    preset = REASON_PRESETS[reason]
    clean_label = (label or "").strip() or preset["label"]
    if reason == "other" and clean_label == "Recargo":
        clean_label = "Recargo operativo"
    if len(clean_label) > 80:
        raise HTTPException(status_code=400, detail="La etiqueta es demasiado larga")

    now = datetime.now(timezone.utc)
    current = list(
        (
            await db.execute(
                select(DeliverySurcharge).where(DeliverySurcharge.active.is_(True))
            )
        ).scalars().all()
    )
    for row in current:
        row.active = False
        row.deactivated_at = now
        row.deactivated_by = actor.id

    surcharge = DeliverySurcharge(
        reason=reason,
        label=clean_label,
        amount=total,
        courier_amount=courier,
        platform_amount=platform,
        starts_at=now,
        ends_at=now + timedelta(minutes=duration),
        active=True,
        notes=(notes or "").strip() or None,
        created_by=actor.id,
    )
    db.add(surcharge)
    await db.flush()
    await log_action(
        db,
        actor.id,
        "delivery_surcharge.activate",
        "delivery_surcharge",
        surcharge.id,
        {
            "reason": reason,
            "label": clean_label,
            "amount": str(total),
            "courier_amount": str(courier),
            "platform_amount": str(platform),
            "ends_at": surcharge.ends_at.isoformat(),
            "duration_minutes": duration,
        },
    )
    return surcharge


async def deactivate_surcharge(
    db: AsyncSession, *, actor, surcharge_id
) -> DeliverySurcharge | None:
    surcharge = await db.get(DeliverySurcharge, surcharge_id)
    if not surcharge:
        return None
    now = datetime.now(timezone.utc)
    surcharge.active = False
    surcharge.deactivated_at = now
    surcharge.deactivated_by = actor.id
    await log_action(
        db,
        actor.id,
        "delivery_surcharge.deactivate",
        "delivery_surcharge",
        surcharge.id,
        {"label": surcharge.label, "amount": str(surcharge.amount or 0)},
    )
    await db.flush()
    return surcharge
