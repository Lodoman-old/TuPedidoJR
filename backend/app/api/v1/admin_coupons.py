"""Cupones manuales de plataforma para el panel de administración."""
import secrets
import string
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.coupon import Coupon
from app.models.coupon_redemption import CouponRedemption
from app.models.user import User
from app.schemas.coupon import CouponOut, PlatformCouponCreate

router = APIRouter()
ALPHABET = string.ascii_uppercase + string.digits


class CouponToggle(BaseModel):
    is_active: bool


def _validate(body: PlatformCouponCreate) -> None:
    if body.discount_type == "percentage" and body.discount_value > 100:
        raise HTTPException(status_code=400, detail="El porcentaje no puede superar 100")
    if body.valid_from and body.valid_until and body.valid_until <= body.valid_from:
        raise HTTPException(
            status_code=400,
            detail="La fecha final debe ser posterior a la inicial",
        )
    if body.max_discount is not None and body.max_discount < 0:
        raise HTTPException(status_code=400, detail="El tope no puede ser negativo")


def _new_code(prefix: str | None) -> str:
    base = (prefix or "JR").strip().upper()
    base = "".join(ch for ch in base if ch.isalnum())[:8] or "JR"
    return f"{base}-{''.join(secrets.choice(ALPHABET) for _ in range(6))}"


@router.get("/coupons")
async def list_platform_coupons(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    coupons = (
        await db.execute(
            select(Coupon)
            .where(Coupon.restaurant_id.is_(None))
            .order_by(Coupon.created_at.desc())
            .limit(300)
        )
    ).scalars().all()
    ids = [coupon.id for coupon in coupons]
    counts = {}
    if ids:
        rows = (
            await db.execute(
                select(
                    CouponRedemption.coupon_id,
                    func.count(CouponRedemption.id),
                )
                .where(CouponRedemption.coupon_id.in_(ids))
                .group_by(CouponRedemption.coupon_id)
            )
        ).all()
        counts = {str(coupon_id): count for coupon_id, count in rows}
    return {
        "coupons": [
            {
                **CouponOut.model_validate(coupon).model_dump(mode="json"),
                "redemptions_count": counts.get(str(coupon.id), 0),
            }
            for coupon in coupons
        ]
    }


@router.post("/coupons", status_code=201)
async def create_platform_coupons(
    body: PlatformCouponCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    _validate(body)
    quantity = body.quantity if body.quantity > 0 else 1
    if quantity == 1 and body.code:
        codes = [body.code.strip().upper()]
    else:
        prefix = body.prefix or body.code or "JR"
        codes = [_new_code(prefix) for _ in range(quantity)]

    existing = set(
        (
            await db.execute(select(Coupon.code).where(Coupon.code.in_(codes)))
        ).scalars().all()
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Ya existe(n) el/los código(s): {', '.join(sorted(existing))}",
        )

    created = []
    for code in codes:
        coupon = Coupon(
            code=code,
            description=body.description,
            discount_type=body.discount_type,
            discount_value=body.discount_value,
            min_order_amount=body.min_order_amount,
            max_discount=body.max_discount,
            max_uses=body.max_uses,
            max_uses_per_user=body.max_uses_per_user,
            first_order_only=body.first_order_only,
            is_active=body.is_active,
            valid_from=body.valid_from,
            valid_until=body.valid_until,
            restaurant_id=None,
        )
        db.add(coupon)
        created.append(coupon)
    await db.commit()
    for coupon in created:
        await db.refresh(coupon)
    return {
        "coupons": [
            CouponOut.model_validate(coupon).model_dump(mode="json")
            for coupon in created
        ]
    }


@router.patch("/coupons/{coupon_id}")
async def toggle_platform_coupon(
    coupon_id: str,
    body: CouponToggle,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    coupon = await db.get(Coupon, coupon_id)
    if not coupon or coupon.restaurant_id is not None:
        raise HTTPException(status_code=404, detail="Cupón de plataforma no encontrado")
    coupon.is_active = body.is_active
    await db.commit()
    await db.refresh(coupon)
    return CouponOut.model_validate(coupon)


@router.get("/coupons/{coupon_id}/redemptions")
async def coupon_redemptions(
    coupon_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    coupon = await db.get(Coupon, coupon_id)
    if not coupon or coupon.restaurant_id is not None:
        raise HTTPException(status_code=404, detail="Cupón de plataforma no encontrado")
    rows = (
        await db.execute(
            select(CouponRedemption, User)
            .join(User, User.id == CouponRedemption.user_id, isouter=True)
            .where(CouponRedemption.coupon_id == coupon.id)
            .order_by(CouponRedemption.created_at.desc())
            .limit(200)
        )
    ).all()
    return {
        "coupon_id": str(coupon.id),
        "code": coupon.code,
        "redemptions": [
            {
                "user_name": user.name if user else "Cliente",
                "order_id": str(redemption.order_id),
                "amount": str(redemption.amount),
                "created_at": redemption.created_at.isoformat()
                if redemption.created_at
                else None,
            }
            for redemption, user in rows
        ],
    }
