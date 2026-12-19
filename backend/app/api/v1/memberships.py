"""Membresías de envío para clientes."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.membership_plan import MembershipPlan
from app.models.user import User
from app.services import membership_service

router = APIRouter()


class MembershipPurchaseIn(BaseModel):
    plan_id: UUID
    proof_url: str = Field(min_length=1)


def _plan_out(plan: MembershipPlan) -> dict:
    return {
        "id": str(plan.id),
        "name": plan.name,
        "description": plan.description,
        "price": str(plan.price),
        "period_days": int(plan.period_days or 30),
        "free_deliveries": int(plan.free_deliveries or 0),
        "max_per_day": int(plan.max_per_day or 1),
        "max_delivery_fee": str(plan.max_delivery_fee or 0),
        "discount_percent": str(plan.discount_percent or 0),
        "max_discount_per_period": str(plan.max_discount_per_period or 0),
        "min_order_amount": str(plan.min_order_amount or 0),
        "max_distance_km": str(plan.max_distance_km or 0),
    }


@router.get("/plans")
async def list_plans(db: AsyncSession = Depends(get_db)):
    plans = (
        await db.execute(
            select(MembershipPlan)
            .where(MembershipPlan.is_active.is_(True))
            .order_by(MembershipPlan.sort_order, MembershipPlan.price)
        )
    ).scalars().all()
    return {"plans": [_plan_out(plan) for plan in plans]}


@router.get("/me")
async def my_membership(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await membership_service.membership_summary(db, current_user)


@router.post("/purchase")
async def purchase_membership(
    body: MembershipPurchaseIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    membership, record = await membership_service.purchase(
        db, current_user, body.plan_id, body.proof_url
    )
    return {
        "membership_id": str(membership.id),
        "status": membership.status,
        "receipt_status": membership.receipt_status,
        "starts_at": membership.starts_at.isoformat()
        if membership.starts_at
        else None,
        "ends_at": membership.ends_at.isoformat() if membership.ends_at else None,
        "validation_status": record.status if record else None,
        "message": (
            "Membresía activada."
            if membership.status == "active"
            else "Pago recibido. Está en revisión."
        ),
    }
