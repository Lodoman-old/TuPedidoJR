"""Administración de planes y membresías."""
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.membership_plan import MembershipPlan
from app.models.user import User
from app.models.user_membership import UserMembership
from app.services import membership_service

router = APIRouter()


class PlanIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    price: Decimal = Field(ge=0)
    period_days: int = Field(default=30, ge=1, le=365)
    free_deliveries: int = Field(default=0, ge=0, le=100)
    max_per_day: int = Field(default=1, ge=0, le=10)
    max_delivery_fee: Decimal = Field(default=Decimal("25"), ge=0)
    discount_percent: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    max_discount_per_period: Decimal = Field(default=Decimal("0"), ge=0)
    min_order_amount: Decimal = Field(default=Decimal("0"), ge=0)
    max_distance_km: Decimal = Field(default=Decimal("6"), ge=0)
    is_active: bool = True
    sort_order: int = 0


class PlanPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    price: Decimal | None = Field(default=None, ge=0)
    period_days: int | None = Field(default=None, ge=1, le=365)
    free_deliveries: int | None = Field(default=None, ge=0, le=100)
    max_per_day: int | None = Field(default=None, ge=0, le=10)
    max_delivery_fee: Decimal | None = Field(default=None, ge=0)
    discount_percent: Decimal | None = Field(default=None, ge=0, le=100)
    max_discount_per_period: Decimal | None = Field(default=None, ge=0)
    min_order_amount: Decimal | None = Field(default=None, ge=0)
    max_distance_km: Decimal | None = Field(default=None, ge=0)
    is_active: bool | None = None
    sort_order: int | None = None


def _plan_out(plan: MembershipPlan) -> dict:
    return {
        "id": str(plan.id),
        "name": plan.name,
        "description": plan.description,
        "price": str(plan.price),
        "period_days": plan.period_days,
        "free_deliveries": plan.free_deliveries,
        "max_per_day": plan.max_per_day,
        "max_delivery_fee": str(plan.max_delivery_fee),
        "discount_percent": str(plan.discount_percent),
        "max_discount_per_period": str(plan.max_discount_per_period or 0),
        "min_order_amount": str(plan.min_order_amount),
        "max_distance_km": str(plan.max_distance_km),
        "is_active": plan.is_active,
        "sort_order": plan.sort_order,
    }


@router.get("/membership-plans")
async def list_plans(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    plans = (
        await db.execute(
            select(MembershipPlan).order_by(
                MembershipPlan.sort_order, MembershipPlan.price
            )
        )
    ).scalars().all()
    return {"plans": [_plan_out(plan) for plan in plans]}


@router.post("/membership-plans", status_code=201)
async def create_plan(
    body: PlanIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    exists = await db.scalar(
        select(MembershipPlan.id).where(MembershipPlan.name == body.name.strip())
    )
    if exists:
        raise HTTPException(status_code=409, detail="Ya existe un plan con ese nombre")
    if Decimal(str(body.discount_percent or 0)) > 0 and Decimal(
        str(body.max_discount_per_period or 0)
    ) <= 0:
        raise HTTPException(
            status_code=400,
            detail="Define el tope de descuento por periodo del plan",
        )
    plan = MembershipPlan(**body.model_dump())
    db.add(plan)
    await db.commit()
    await db.refresh(plan)
    return _plan_out(plan)


@router.patch("/membership-plans/{plan_id}")
async def update_plan(
    plan_id: UUID,
    body: PlanPatch,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    plan = await db.get(MembershipPlan, plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan no encontrado")
    updates = body.model_dump(exclude_unset=True)
    new_percent = updates.get("discount_percent", plan.discount_percent)
    new_cap = updates.get(
        "max_discount_per_period", plan.max_discount_per_period
    )
    if Decimal(str(new_percent or 0)) > 0 and Decimal(str(new_cap or 0)) <= 0:
        raise HTTPException(
            status_code=400,
            detail="Define el tope de descuento por periodo del plan",
        )
    for key, value in updates.items():
        setattr(plan, key, value)
    await db.commit()
    await db.refresh(plan)
    return _plan_out(plan)


@router.get("/memberships")
async def list_memberships(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    rows = (
        await db.execute(
            select(UserMembership, User)
            .join(User, User.id == UserMembership.user_id)
            .options(selectinload(UserMembership.plan))
            .order_by(UserMembership.created_at.desc())
            .limit(300)
        )
    ).all()
    return {
        "memberships": [
            {
                "id": str(membership.id),
                "user_id": str(user.id),
                "user_name": user.name,
                "user_email": user.email,
                "plan_name": membership.plan.name if membership.plan else "",
                "status": membership.status,
                "receipt_status": membership.receipt_status,
                "price_paid": str(membership.price_paid),
                "starts_at": membership.starts_at.isoformat()
                if membership.starts_at
                else None,
                "ends_at": membership.ends_at.isoformat()
                if membership.ends_at
                else None,
                "deliveries_used": membership.deliveries_used,
                "created_at": membership.created_at.isoformat()
                if membership.created_at
                else None,
            }
            for membership, user in rows
        ]
    }


@router.post("/memberships/{membership_id}/activate")
async def activate_membership(
    membership_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    membership = await db.scalar(
        select(UserMembership)
        .where(UserMembership.id == membership_id)
        .options(selectinload(UserMembership.plan))
    )
    if not membership:
        raise HTTPException(status_code=404, detail="Membresía no encontrada")
    await membership_service.activate(db, membership)
    await db.commit()
    await db.refresh(membership)
    return {
        "id": str(membership.id),
        "status": membership.status,
        "ends_at": membership.ends_at.isoformat()
        if membership.ends_at
        else None,
    }


@router.post("/memberships/{membership_id}/reject")
async def reject_membership(
    membership_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    membership = await db.get(UserMembership, membership_id)
    if not membership:
        raise HTTPException(status_code=404, detail="Membresía no encontrada")
    membership.status = "rejected"
    membership.receipt_status = "rejected"
    await db.commit()
    return {"id": str(membership.id), "status": membership.status}
