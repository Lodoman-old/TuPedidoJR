"""Administración de recargos temporales de reparto."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.delivery_surcharge import DeliverySurcharge
from app.models.user import User
from app.services import delivery_surcharge_service as service

router = APIRouter()


class SurchargeActivateIn(BaseModel):
    reason: str = "other"
    label: str | None = Field(default=None, max_length=80)
    amount: Decimal = Field(..., gt=0)
    duration_minutes: int = Field(..., ge=1, le=1440)
    notes: str | None = Field(default=None, max_length=500)


@router.get("/delivery-surcharges")
async def list_delivery_surcharges(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    now = datetime.now(timezone.utc)
    rows = list(
        (
            await db.execute(
                select(DeliverySurcharge)
                .order_by(DeliverySurcharge.created_at.desc())
                .limit(30)
            )
        ).scalars().all()
    )
    active = await service.get_active_surcharge(db, now)
    return {
        "active": service.serialize_surcharge(active, now) if active else None,
        "history": [service.serialize_surcharge(row, now) for row in rows],
        "presets": [
            {
                "reason": key,
                "label": preset["label"],
                "amount": preset["amount"],
                "duration_minutes": preset["duration_minutes"],
            }
            for key, preset in service.REASON_PRESETS.items()
        ],
        "courier_percent": int(service.COURIER_PERCENT),
        "platform_percent": int(service.PLATFORM_PERCENT),
    }


@router.post("/delivery-surcharges")
async def activate_delivery_surcharge(
    body: SurchargeActivateIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    surcharge = await service.activate_surcharge(
        db,
        actor=current_user,
        reason=body.reason,
        label=body.label,
        amount=body.amount,
        duration_minutes=body.duration_minutes,
        notes=body.notes,
    )
    await db.commit()
    await db.refresh(surcharge)
    now = datetime.now(timezone.utc)
    return {
        "surcharge": service.serialize_surcharge(surcharge, now),
        "active": service.serialize_surcharge(surcharge, now),
    }


@router.post("/delivery-surcharges/{surcharge_id}/deactivate")
async def deactivate_delivery_surcharge(
    surcharge_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    surcharge = await service.deactivate_surcharge(
        db, actor=current_user, surcharge_id=surcharge_id
    )
    if not surcharge:
        raise HTTPException(status_code=404, detail="Recargo no encontrado")
    await db.commit()
    await db.refresh(surcharge)
    now = datetime.now(timezone.utc)
    return {
        "surcharge": service.serialize_surcharge(surcharge, now),
        "active": None,
    }
