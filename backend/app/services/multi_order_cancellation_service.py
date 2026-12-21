"""Cancelaciones y recálculo de envíos de pedidos multinegocio."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.coupon import Coupon
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.user import User
from app.models.user_credit import UserCredit
from app.models.user_membership import MembershipDeliveryUse
from app.services.cancellation_service import can_cancel, get_policy
from app.services.coupon_service import remove_redemption
from app.services.inventory_service import restore_for_order
from app.services.membership_service import restore_delivery
from app.services.multi_order_service import derive_group_status
from app.services.order_service import get_setting_value
from app.services.referral_service import restore_credit
from app.services.rounding import round_half_down


async def _fee_settings(
    db: AsyncSession,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    async def setting(key: str, default: str) -> Decimal:
        try:
            return max(
                round_half_down(
                    Decimal(str(await get_setting_value(db, key, default)))
                ),
                Decimal("0.00"),
            )
        except (InvalidOperation, TypeError, ValueError):
            return Decimal(default)

    base = await setting("DELIVERY_BASE_FEE", "25.0")
    extra = await setting("MULTI_BUSINESS_EXTRA_FEE", "10.0")
    free_radius = await setting("DELIVERY_FREE_RADIUS_KM", "6.0")
    per_km = await setting("DELIVERY_EXTRA_FEE_PER_KM", "5.0")
    return base, extra, free_radius, per_km


def _route_fee(
    distance_km,
    base: Decimal,
    free_radius: Decimal,
    per_km: Decimal,
) -> Decimal:
    fee = base
    if (
        distance_km is not None
        and free_radius > 0
        and Decimal(str(distance_km)) > free_radius
    ):
        fee += (Decimal(str(distance_km)) - free_radius) * per_km
    return max(round_half_down(fee), Decimal("0.00"))


async def _rebalance_active(
    db: AsyncSession,
    group: OrderGroup,
    active: list[Order],
    base_fee: Decimal,
    extra_fee: Decimal,
    points_redeemed: int,
    old_primary_ids: list,
) -> None:
    total_tip = Decimal(group.tip_amount or 0)
    subtotal_total = sum((Decimal(o.subtotal or 0) for o in active), Decimal("0"))
    allocated_tip = Decimal("0")
    for index, order in enumerate(active):
        order.delivery_fee = base_fee if index == 0 else extra_fee
        if index == len(active) - 1:
            tip_part = total_tip - allocated_tip
        else:
            tip_part = (
                round_half_down(total_tip * Decimal(order.subtotal or 0) / subtotal_total)
                if subtotal_total > 0
                else Decimal("0.00")
            )
        tip_part = max(round_half_down(tip_part), Decimal("0.00"))
        allocated_tip += tip_part
        order.tip_amount = tip_part
        surcharge_courier_part = (
            Decimal(group.surcharge_courier or 0)
            if index == 0
            else Decimal("0.00")
        )
        order.delivery_earnings = round_half_down(
            Decimal(order.delivery_fee or 0) + tip_part + surcharge_courier_part
        )
        order.flat_usage_fee = Decimal("0.00")
        order.guest_service_fee = Decimal("0.00")
        order.loyalty_discount = Decimal("0.00")
        order.points_redeemed = 0
        order.referral_credit_amount = Decimal("0.00")
        order.membership_id = None
        order.membership_discount = Decimal("0.00")
        order.surcharge_id = None
        order.surcharge_label = None
        order.surcharge_total = Decimal("0.00")
        order.surcharge_courier = Decimal("0.00")
        order.surcharge_platform = Decimal("0.00")

    primary = active[0]
    primary.flat_usage_fee = Decimal(group.service_fee or 0)
    primary.guest_service_fee = Decimal(group.guest_service_fee or 0)
    primary.loyalty_discount = Decimal(group.loyalty_discount or 0)
    primary.points_redeemed = int(points_redeemed or 0)
    primary.referral_credit_amount = Decimal(group.referral_credit_amount or 0)
    primary.membership_id = group.membership_id
    primary.membership_discount = Decimal(group.membership_discount or 0)
    primary.surcharge_id = group.surcharge_id
    primary.surcharge_label = group.surcharge_label
    primary.surcharge_total = Decimal(group.surcharge_total or 0)
    primary.surcharge_courier = Decimal(group.surcharge_courier or 0)
    primary.surcharge_platform = Decimal(group.surcharge_platform or 0)

    if group.membership_id and old_primary_ids:
        await db.execute(
            update(MembershipDeliveryUse)
            .where(
                MembershipDeliveryUse.membership_id == group.membership_id,
                MembershipDeliveryUse.order_id.in_(old_primary_ids),
            )
            .values(order_id=primary.id)
        )
    if Decimal(group.referral_credit_amount or 0) > 0 and old_primary_ids:
        await db.execute(
            update(UserCredit)
            .where(UserCredit.used_order_id.in_(old_primary_ids))
            .values(used_order_id=primary.id)
        )

    for index, order in enumerate(active):
        base_total = (
            Decimal(order.subtotal or 0)
            + Decimal(order.delivery_fee or 0)
            - Decimal(order.discount_amount or 0)
            + Decimal(order.tip_amount or 0)
        )
        if index == 0:
            base_total += (
                Decimal(group.service_fee or 0)
                + Decimal(group.guest_service_fee or 0)
                + Decimal(group.surcharge_total or 0)
                - Decimal(group.loyalty_discount or 0)
                - Decimal(group.referral_credit_amount or 0)
                - Decimal(group.membership_discount or 0)
            )
        order.total = max(round_half_down(base_total), Decimal("0.00"))

    group.subtotal = round_half_down(
        sum((Decimal(o.subtotal or 0) for o in active), Decimal("0"))
    )
    group.delivery_total = round_half_down(
        base_fee + extra_fee * (len(active) - 1)
    )
    group.tip_amount = round_half_down(total_tip)
    group.total = round_half_down(
        sum((Decimal(o.total or 0) for o in active), Decimal("0"))
    )
    group.status = derive_group_status(active)


async def cancel_suborder(
    db: AsyncSession,
    order: Order,
    *,
    actor_id,
    role: str,
    reason: str | None = None,
    now: datetime | None = None,
) -> dict:
    policy = await get_policy(db)
    allowed, message = can_cancel(order, role, policy["window_min"], now)
    if not allowed:
        raise ValueError(message)
    now = now or datetime.now(timezone.utc)
    group = await db.get(OrderGroup, order.parent_order_id)
    if not group:
        raise ValueError("El pedido padre no existe")
    children = list(
        (
            await db.execute(
                select(Order)
                .where(Order.parent_order_id == group.id)
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )
    old_total = Decimal(group.total or 0)
    used_points = sum(int(c.points_redeemed or 0) for c in children)
    old_primary_ids = [
        c.id
        for c in children
        if (c.flat_usage_fee or 0) > 0
        or (c.membership_discount or 0) > 0
        or (c.referral_credit_amount or 0) > 0
        or int(c.points_redeemed or 0) > 0
    ]
    base_setting, extra_fee, free_radius, per_km = await _fee_settings(db)

    await restore_for_order(db, order)
    if order.coupon_id:
        coupon = await db.get(Coupon, order.coupon_id)
        if coupon and coupon.current_uses and coupon.current_uses > 0:
            coupon.current_uses -= 1
        await remove_redemption(db, order.id)

    order.status = "cancelled"
    order.cancelled_at = now
    order.cancelled_by = actor_id
    order.cancellation_reason = (reason or "").strip() or None

    active = [
        c for c in children
        if c.id != order.id and c.status not in ("cancelled", "delivery_failed")
    ]
    if not active:
        # Cancelación total del pedido padre: devolver beneficios de plataforma.
        for child in children:
            await restore_delivery(db, child)
            if child.referral_credit_amount:
                await restore_credit(db, child)
                child.referral_credit_amount = Decimal("0.00")
            child.points_redeemed = 0
            child.loyalty_discount = Decimal("0.00")
        if used_points:
            customer = await db.get(User, order.user_id)
            if customer:
                customer.loyalty_points = int(customer.loyalty_points or 0) + used_points
        if group.payment_method == "cash":
            refund_amount = Decimal("0.00")
            refund_status = "not_required"
            order.payment_status = "cancelled"
            group.payment_status = "cancelled"
        elif group.payment_status in ("approved", "paid"):
            if policy["refund_enabled"]:
                refund_amount = max(
                    old_total - Decimal(group.guest_service_fee or 0), Decimal("0.00")
                )
                refund_status = "pending"
                order.payment_status = group.payment_status
            else:
                refund_amount = Decimal("0.00")
                refund_status = "not_required"
                order.payment_status = group.payment_status
        else:
            refund_amount = Decimal("0.00")
            refund_status = "not_required"
            order.payment_status = "cancelled"
            group.payment_status = "cancelled"
        order.refund_amount = refund_amount
        order.refund_status = refund_status
        group.status = "cancelled"
        group.cancelled_at = now
        group.cancelled_by = actor_id
        group.cancellation_reason = order.cancellation_reason
        group.refund_amount = refund_amount
        group.refund_status = refund_status
        return {
            "refund_amount": refund_amount,
            "refund_status": refund_status,
            "group_cancelled": True,
        }

    remaining_base_fee = max(
        (
            _route_fee(
                child.delivery_distance_km,
                base_setting,
                free_radius,
                per_km,
            )
            for child in active
        ),
        default=base_setting,
    )
    await _rebalance_active(
        db,
        group,
        active,
        remaining_base_fee,
        extra_fee,
        used_points,
        old_primary_ids,
    )
    # El subpedido cancelado ya no conserva cargos compartidos.
    order.flat_usage_fee = Decimal("0.00")
    order.guest_service_fee = Decimal("0.00")
    order.loyalty_discount = Decimal("0.00")
    order.points_redeemed = 0
    order.referral_credit_amount = Decimal("0.00")
    order.membership_id = None
    order.membership_discount = Decimal("0.00")
    order.surcharge_id = None
    order.surcharge_label = None
    order.surcharge_total = Decimal("0.00")
    order.surcharge_courier = Decimal("0.00")
    order.surcharge_platform = Decimal("0.00")

    new_total = Decimal(group.total or 0)
    diff = max(old_total - new_total, Decimal("0.00"))
    if group.payment_method == "cash":
        order.refund_amount = Decimal("0.00")
        order.refund_status = "not_required"
        order.payment_status = "cancelled"
    elif group.payment_status in ("approved", "paid"):
        if policy["refund_enabled"] and diff > 0:
            order.refund_amount = diff
            order.refund_status = "pending"
            order.payment_status = group.payment_status
            group.refund_amount = Decimal(group.refund_amount or 0) + diff
            group.refund_status = "pending"
        else:
            order.refund_amount = Decimal("0.00")
            order.refund_status = "not_required"
            order.payment_status = group.payment_status
    else:
        order.refund_amount = Decimal("0.00")
        order.refund_status = "not_required"
        order.payment_status = "cancelled"
    return {
        "refund_amount": order.refund_amount,
        "refund_status": order.refund_status,
        "group_cancelled": False,
    }
