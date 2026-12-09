"""Cancellation and refund business rules.

Policy (all values configurable from ``settings``):

* The customer can always cancel while the order is ``pending`` (the
  restaurant has not accepted it yet).
* After the restaurant confirms, the customer has ``CANCELLATION_WINDOW_MIN``
  minutes to cancel.
* The restaurant can cancel while the order is pending, confirmed, preparing
  or ready (never after the courier picked it up).
* A superuser can cancel any order that is not already delivered/cancelled.
* Cash orders never generate a refund. Paid online orders generate a pending
  refund when ``CANCELLATION_REFUND_ENABLED`` is on.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.coupon import Coupon
from app.models.order import Order
from app.services.order_service import get_setting_value
from app.services import recarga_service

CUSTOMER_DEFAULT_STATUSES = ["pending", "confirmed", "awaiting_courier"]
RESTAURANT_DEFAULT_STATUSES = ["pending", "confirmed", "awaiting_courier", "preparing", "ready"]

STATUS_LABELS = {
    "pending": "pendiente",
    "confirmed": "confirmado",
    "awaiting_courier": "esperando repartidor",
    "preparing": "en preparación",
    "ready": "listo",
    "in_delivery": "en reparto",
    "picked_up": "recogido",
    "delivered": "entregado",
    "cancelled": "cancelado",
}


async def get_policy(db: AsyncSession) -> dict:
    try:
        window = int(await get_setting_value(db, "CANCELLATION_WINDOW_MIN", "5") or 5)
    except (TypeError, ValueError):
        window = 5
    refund_enabled = (
        await get_setting_value(db, "CANCELLATION_REFUND_ENABLED", "true")
    ).lower() == "true"
    return {
        "customer_allowed_statuses": CUSTOMER_DEFAULT_STATUSES,
        "restaurant_allowed_statuses": RESTAURANT_DEFAULT_STATUSES,
        "window_min": max(window, 0),
        "refund_enabled": refund_enabled,
        "customer_message": (
            "Puedes cancelar sin costo mientras el negocio no acepte el pedido. "
            f"Después de confirmado tienes {max(window, 0)} minutos. "
            "Si el pedido está esperando repartidor, puedes cancelarlo sin costo."
        ),
    }


def _check_window(order: Order, window_min: int, now: datetime) -> bool:
    if window_min <= 0:
        return False
    reference = order.confirmed_at or order.placed_at
    if reference is None:
        return False
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return now - reference <= timedelta(minutes=window_min)


def can_cancel(order: Order, role: str, window_min: int, now: datetime | None = None) -> tuple[bool, str]:
    now = now or datetime.now(timezone.utc)
    status = order.status

    if status in ("delivered", "cancelled"):
        return False, "El pedido ya no se puede cancelar"

    if role == "admin":
        return True, ""

    if role == "restaurant":
        if status in RESTAURANT_DEFAULT_STATUSES:
            return True, ""
        return False, (
            f"El pedido está {STATUS_LABELS.get(status, status)} y ya no puede "
            "cancelarse desde el negocio"
        )

    # Customer
    if status == "pending":
        return True, ""
    if status == "awaiting_courier":
        return True, ""
    if status == "confirmed":
        if _check_window(order, window_min, now):
            return True, ""
        return False, (
            "El pedido ya fue confirmado y pasó el tiempo de cancelación. "
            "Contacta al negocio para más ayuda."
        )
    return False, (
        f"El pedido está {STATUS_LABELS.get(status, status)} y ya no puede cancelarse. "
        "Contacta al negocio para más ayuda."
    )


async def build_refund(db: AsyncSession, order: Order) -> tuple[Decimal, str, str]:
    """Return ``(refund_amount, refund_status, payment_status)``."""
    refund_enabled = (
        await get_setting_value(db, "CANCELLATION_REFUND_ENABLED", "true")
    ).lower() == "true"
    total = Decimal(order.total or 0)

    if order.payment_method == "cash":
        return Decimal("0.00"), "not_required", "cancelled"

    if order.payment_status == "refunded":
        return total, "refunded", "refunded"

    if order.payment_status in ("approved", "paid"):
        if refund_enabled:
            # MP/transfer refunds are processed manually for now (gateways are
            # disabled), so the order is flagged as pending refund. El cargo
            # extra de invitado no se devuelve: el gasto ya se hizo.
            non_refundable = Decimal(order.guest_service_fee or 0)
            refundable = max(total - non_refundable, Decimal("0.00"))
            return refundable, "pending", order.payment_status
        return Decimal("0.00"), "not_required", order.payment_status

    return Decimal("0.00"), "not_required", "cancelled"


async def apply_cancellation(
    db: AsyncSession,
    order: Order,
    actor_id,
    role: str,
    reason: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Validate and apply a cancellation. Raises ``ValueError`` if not allowed."""
    policy = await get_policy(db)
    allowed, message = can_cancel(order, role, policy["window_min"], now)
    if not allowed:
        raise ValueError(message)

    refund_amount, refund_status, payment_status = await build_refund(db, order)
    now = now or datetime.now(timezone.utc)

    order.status = "cancelled"
    order.cancelled_at = now
    order.cancelled_by = actor_id
    order.cancellation_reason = (reason or "").strip() or None
    order.refund_amount = refund_amount
    order.refund_status = refund_status
    order.payment_status = payment_status

    if (order.recharge_amount or 0) > 0:
        if order.payment_method == "cash":
            await recarga_service.charge_cancelled_checkout_recharge(db, order)
        elif order.payment_status in ("approved", "paid"):
            # La recarga ya se aplicó: el reembolso solo cubre el pedido,
            # no el monto de la recarga.
            order.recharge_status = "retained"
        else:
            await recarga_service.cancel_pending_checkout_recharge(
                db, order, "Pedido cancelado antes de confirmar el pago."
            )
            order.recharge_status = "cancelled"

    if order.coupon_id:
        result = await db.execute(select(Coupon).where(Coupon.id == order.coupon_id))
        coupon = result.scalar_one_or_none()
        if coupon and coupon.current_uses and coupon.current_uses > 0:
            coupon.current_uses -= 1
        from app.services.coupon_service import remove_redemption

        await remove_redemption(db, order.id)

    if order.points_redeemed:
        from app.models.user import User

        result = await db.execute(select(User).where(User.id == order.user_id))
        customer = result.scalar_one_or_none()
        if customer:
            customer.loyalty_points = int(customer.loyalty_points or 0) + int(order.points_redeemed)

    if order.referral_credit_amount:
        from app.services.referral_service import restore_credit

        await restore_credit(db, order)

    from app.services.inventory_service import restore_for_order

    await restore_for_order(db, order)

    from app.services.membership_service import restore_delivery

    await restore_delivery(db, order)

    if order.delivery_person_id:
        from app.models.delivery_person import DeliveryPerson

        result = await db.execute(
            select(DeliveryPerson).where(DeliveryPerson.id == order.delivery_person_id)
        )
        courier = result.scalar_one_or_none()
        if courier and courier.current_order_id == order.id:
            courier.current_order_id = None
            courier.is_available = True

    if order.debt_charged:
        from app.models.user import User

        result = await db.execute(select(User).where(User.id == order.user_id))
        customer = result.scalar_one_or_none()
        if customer:
            customer.pending_balance = (customer.pending_balance or Decimal("0")) + order.debt_charged

    return {
        "refund_amount": refund_amount,
        "refund_status": refund_status,
        "payment_status": payment_status,
    }
