"""Reglas de cupones compartidas por validación y creación de pedidos."""
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.coupon import Coupon
from app.models.coupon_redemption import CouponRedemption
from app.models.order import Order
from app.services.rounding import round_half_down


async def evaluate_coupon(
    db: AsyncSession,
    code: str | None,
    restaurant_id,
    subtotal: Decimal,
    user_id=None,
) -> tuple[Coupon | None, Decimal, str | None]:
    """Devuelve (cupón, descuento, error). El error es None si es válido."""
    value = (code or "").strip().upper()
    if not value:
        return None, Decimal("0.00"), "Escribe un código de cupón"

    coupon = (
        await db.execute(select(Coupon).where(Coupon.code == value))
    ).scalar_one_or_none()
    if not coupon:
        return None, Decimal("0.00"), "Cupón no encontrado"
    if not coupon.is_active:
        return None, Decimal("0.00"), "Cupón inactivo"

    now = datetime.now(timezone.utc)
    if coupon.valid_from and now < coupon.valid_from:
        return None, Decimal("0.00"), "Cupón aún no válido"
    if coupon.valid_until and now > coupon.valid_until:
        return None, Decimal("0.00"), "Cupón expirado"
    if coupon.max_uses > 0 and coupon.current_uses >= coupon.max_uses:
        return None, Decimal("0.00"), "Cupón agotado"
    if coupon.restaurant_id and str(coupon.restaurant_id) != str(restaurant_id):
        return None, Decimal("0.00"), "Cupón no válido para este negocio"
    if subtotal < coupon.min_order_amount:
        return (
            None,
            Decimal("0.00"),
            f"Pedido mínimo: ${coupon.min_order_amount:.2f}",
        )

    if user_id:
        if coupon.first_order_only:
            prior_orders = await db.scalar(
                select(func.count(Order.id)).where(
                    Order.user_id == user_id,
                    Order.status != "cancelled",
                )
            )
            if prior_orders:
                return (
                    None,
                    Decimal("0.00"),
                    "Este cupón es válido solo en tu primera compra",
                )
        if (coupon.max_uses_per_user or 0) > 0:
            used = await db.scalar(
                select(func.count(CouponRedemption.id)).where(
                    CouponRedemption.coupon_id == coupon.id,
                    CouponRedemption.user_id == user_id,
                )
            )
            if used >= coupon.max_uses_per_user:
                return (
                    None,
                    Decimal("0.00"),
                    "Ya usaste este cupón el máximo de veces permitido",
                )

    if coupon.discount_type == "percentage":
        raw = subtotal * (coupon.discount_value / Decimal("100"))
        if coupon.max_discount is not None and raw > coupon.max_discount:
            raw = coupon.max_discount
    else:
        raw = coupon.discount_value

    discount = round_half_down(min(raw, subtotal))
    if discount <= 0:
        return None, Decimal("0.00"), "El cupón no aplica a este pedido"
    return coupon, discount, None


async def record_redemption(
    db: AsyncSession,
    coupon: Coupon,
    user_id,
    order_id,
    amount: Decimal,
) -> None:
    db.add(
        CouponRedemption(
            coupon_id=coupon.id,
            user_id=user_id,
            order_id=order_id,
            amount=amount,
        )
    )


async def remove_redemption(db: AsyncSession, order_id) -> None:
    await db.execute(
        delete(CouponRedemption).where(CouponRedemption.order_id == order_id)
    )
