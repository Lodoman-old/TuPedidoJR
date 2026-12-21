"""Pagos por transferencia de pedidos multinegocio (nivel pedido padre)."""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.coupon import Coupon
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.receipt_validation import ReceiptValidation
from app.models.user import User
from app.services import bank_service
from app.services.audit_service import log_action
from app.services.beka_service import schedule_beka_order_webhook
from app.services.cep_validation_service import CepValidationError, validate_transfer
from app.services.coupon_service import remove_redemption
from app.services.email_service import send_email
from app.services.file_service import save_document
from app.services.inventory_service import restore_for_order
from app.services.membership_service import restore_delivery
from app.services.order_service import get_setting_value
from app.services.push_service import (
    notify_admin_transfer_failed,
    schedule_admin_transfer_review,
    schedule_order_release,
    send_to_user,
)
from app.services.receipt_validation_service import (
    TRANSFER as TRANSFER_RECEIPT,
    create_and_validate,
    match_receiver_account,
)
from app.services.referral_service import restore_credit

logger = logging.getLogger(__name__)


async def _group_children(db: AsyncSession, group_id):
    return list(
        (
            await db.execute(
                select(Order)
                .where(Order.parent_order_id == group_id)
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )


async def _load_owned_group(
    db: AsyncSession, user: User, group_id
) -> OrderGroup:
    group = await db.get(OrderGroup, group_id)
    if not group or (not user.is_superuser and group.user_id != user.id):
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    return group


async def _cancel_pending_group_resources(
    db: AsyncSession, group: OrderGroup, reason: str
) -> list[Order]:
    orders = await _group_children(db, group.id)
    now = datetime.now(timezone.utc)
    for order in orders:
        if order.status == "cancelled":
            continue
        order.status = "cancelled"
        order.cancelled_at = now
        order.cancellation_reason = reason
        order.payment_status = "cancelled"
        await restore_for_order(db, order)
        await restore_delivery(db, order)
        if order.coupon_id:
            coupon = await db.get(Coupon, order.coupon_id)
            if coupon and coupon.current_uses and coupon.current_uses > 0:
                coupon.current_uses -= 1
            await remove_redemption(db, order.id)
        if order.points_redeemed:
            customer = await db.get(User, order.user_id)
            if customer:
                customer.loyalty_points = int(customer.loyalty_points or 0) + int(
                    order.points_redeemed
                )
            order.points_redeemed = 0
        if order.referral_credit_amount:
            await restore_credit(db, order)
            order.referral_credit_amount = Decimal("0.00")
    group.status = "cancelled"
    group.cancelled_at = now
    group.cancellation_reason = reason
    group.payment_status = "cancelled"
    return orders


async def _notify_group_failed(
    db: AsyncSession,
    customer: User | None,
    group: OrderGroup,
    amount: Decimal,
    *,
    cancelled: bool,
) -> None:
    if not customer:
        return
    short = str(group.id)[:8].upper()
    if cancelled:
        title = "Pedido cancelado"
        message = (
            f"Tu pedido múltiple #{short} se canceló porque no se confirmó el pago "
            "por transferencia."
        )
        subject = f"Pedido #{short} cancelado"
    else:
        title = "Transferencia no confirmada"
        message = (
            f"No pudimos confirmar tu transferencia del pedido #{short}. "
            f"El monto de ${amount:,.2f} se agregó a tu saldo pendiente."
        )
        subject = f"Transferencia no confirmada · Pedido #{short}"
    try:
        await send_to_user(
            db,
            customer.id,
            title,
            message,
            {"type": "transfer_failed", "multi_order_id": str(group.id)},
            "red",
        )
    except Exception:
        logger.exception("No se pudo enviar push de transferencia fallida")
    if customer.email and not customer.email.endswith("@guest.tupedidojr.com"):
        try:
            await send_email(
                db,
                customer.email,
                subject,
                f"<p>{message}</p>",
                message,
            )
        except Exception:
            logger.exception("No se pudo enviar correo de transferencia fallida")


async def _schedule_group_release(orders: list[Order]) -> None:
    for order in orders:
        schedule_order_release(str(order.id))
        schedule_beka_order_webhook(str(order.id))


async def _apply_group_cep_payment(
    db: AsyncSession,
    group: OrderGroup,
    actor_id,
    *,
    tracking_key: str,
    sender_bank: str | None,
    receiver_bank: str,
    cep_payload: dict,
) -> list[Order]:
    key = (tracking_key or "").strip()
    if key:
        duplicate_group = await db.scalar(
            select(OrderGroup.id).where(
                OrderGroup.transfer_tracking_key == key,
                OrderGroup.id != group.id,
            )
        )
        duplicate_order = await db.scalar(
            select(Order.id).where(Order.transfer_tracking_key == key)
        )
        if duplicate_group or duplicate_order:
            raise HTTPException(
                status_code=409,
                detail="Esa transferencia ya fue usada en otro pedido.",
            )
        group.transfer_tracking_key = key
    now = datetime.now(timezone.utc)
    group.cep_status = "valid"
    group.cep_validated_at = now
    group.cep_sender_bank = sender_bank
    group.cep_receiver_bank = receiver_bank
    group.cep_payload = cep_payload
    group.payment_status = "approved"
    orders = await _group_children(db, group.id)
    for order in orders:
        order.payment_status = "approved"
        order.cep_status = "valid"
        order.cep_validated_at = now
    await log_action(
        db,
        actor_id,
        "transfer.cep_validated",
        "order_group",
        group.id,
        {"clave_rastreo": key, "total": str(group.total_to_pay)},
    )
    await db.commit()
    await _schedule_group_release(orders)
    return orders


async def validate_group_transfer(
    db: AsyncSession,
    user: User,
    group_id,
    body,
) -> dict:
    group = await _load_owned_group(db, user, group_id)
    if group.payment_status == "approved":
        return {
            "payment_status": "approved",
            "cep_status": group.cep_status or "valid",
            "message": "Este pedido ya está pagado.",
        }
    if group.payment_method != "transfer":
        raise HTTPException(status_code=400, detail="Este pedido no es por transferencia")
    if group.status == "cancelled":
        raise HTTPException(status_code=400, detail="El pedido está cancelado")
    enabled = (
        await get_setting_value(db, "CEP_ENABLED", "false")
    ).lower() == "true"
    if not enabled:
        raise HTTPException(
            status_code=400,
            detail=(
                "La validación automática con Banxico no está activada. "
                "Sube tu comprobante para revisión."
            ),
        )
    try:
        accounts = await bank_service.receiver_accounts(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sender_bank = str(body.sender_bank or "").strip()
    receiver = next(
        (
            account
            for account in accounts
            if account["bank_code"] != sender_bank
        ),
        accounts[0],
    )
    key = body.clave_rastreo.strip()
    duplicate_group = await db.scalar(
        select(OrderGroup.id).where(
            OrderGroup.transfer_tracking_key == key,
            OrderGroup.id != group.id,
        )
    )
    duplicate_order = await db.scalar(
        select(Order.id).where(Order.transfer_tracking_key == key)
    )
    if duplicate_group or duplicate_order:
        raise HTTPException(
            status_code=409,
            detail="Esa transferencia ya fue usada en otro pedido.",
        )
    force_closed = (
        await get_setting_value(db, "CEP_FORCE_CLOSED", "false")
    ).lower() == "true"
    if force_closed:
        group.cep_status = "review"
        await db.commit()
        raise HTTPException(
            status_code=409,
            detail=(
                "Banxico está cerrado (simulación). Sube tu comprobante "
                "para validarlo con el respaldo de Gemini."
            ),
        )
    amount_cents = int((Decimal(group.total_to_pay or 0) * 100).to_integral_value())
    transfer_date = body.transfer_date or date.today()
    try:
        cep = await validate_transfer(
            clave_rastreo=key,
            sender_bank=body.sender_bank,
            receiver_bank=receiver["bank_code"],
            receiver_account=receiver["clabe"],
            amount_cents=amount_cents,
            transfer_date=transfer_date,
        )
    except CepValidationError as exc:
        status_by_error = {
            "not_found": 404,
            "pending": 409,
            "rate_limited": 429,
            "invalid_bank": 400,
            "invalid_account": 400,
            "missing_key": 400,
            "invalid_amount": 400,
            "invalid_date": 400,
            "closed": 409,
            "amount_mismatch": 409,
            "account_mismatch": 409,
            "receiver_mismatch": 409,
            "sender_mismatch": 409,
            "key_mismatch": 409,
            "same_bank": 409,
            "error": 502,
        }
        review_statuses = {
            "not_found",
            "pending",
            "rate_limited",
            "closed",
            "amount_mismatch",
            "account_mismatch",
            "receiver_mismatch",
            "sender_mismatch",
            "key_mismatch",
            "same_bank",
            "error",
        }
        if exc.status in review_statuses:
            group.cep_status = "review"
            await db.commit()
        raise HTTPException(
            status_code=status_by_error.get(exc.status, 502),
            detail=exc.message,
        ) from exc
    await _apply_group_cep_payment(
        db,
        group,
        user.id,
        tracking_key=key,
        sender_bank=body.sender_bank,
        receiver_bank=receiver["bank_code"],
        cep_payload=cep,
    )
    return {
        "payment_status": "approved",
        "cep_status": "valid",
        "message": "Pago validado por Banxico. Los negocios ya pueden preparar tu pedido.",
    }


async def validate_group_transfer_receipt(
    db: AsyncSession,
    user: User,
    group_id,
    file,
) -> dict:
    group = await _load_owned_group(db, user, group_id)
    if group.payment_status == "approved":
        return {
            "payment_status": "approved",
            "cep_status": group.cep_status or "valid",
            "message": "Este pedido ya está pagado.",
        }
    if group.payment_method != "transfer":
        raise HTTPException(status_code=400, detail="Este pedido no es por transferencia")
    if group.status == "cancelled":
        raise HTTPException(status_code=400, detail="El pedido está cancelado")
    enabled = (
        await get_setting_value(db, "CEP_ENABLED", "false")
    ).lower() == "true"
    if not enabled:
        raise HTTPException(
            status_code=400,
            detail="La validación automática con Banxico no está activada.",
        )
    provider = (
        await get_setting_value(db, "RECEIPT_VALIDATION_PROVIDER", "gemini")
    ).strip().lower()
    if provider != "apicep":
        raise HTTPException(
            status_code=400,
            detail="La lectura automática de comprobantes no está activada.",
        )
    validation_enabled = (
        await get_setting_value(db, "RECEIPT_VALIDATION_ENABLED", "false")
    ).lower() == "true"
    if not validation_enabled:
        raise HTTPException(
            status_code=400,
            detail="La lectura automática de comprobantes no está activada.",
        )
    if not (await get_setting_value(db, "APICEP_API_KEY", "")).strip():
        gemini_key = (
            await get_setting_value(db, "GEMINI_API_KEY", "")
        ).strip()
        if not gemini_key:
            raise HTTPException(
                status_code=400,
                detail="La validación automática no está configurada.",
            )
    try:
        accounts = await bank_service.receiver_accounts(db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    expected_recipient = " o ".join(
        f"{account['clabe']} {account.get('holder') or ''}".strip()
        for account in accounts
    )
    receiver_bank = accounts[0]["bank_code"]
    try:
        file_url = await save_document(file)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record = await create_and_validate(
        db,
        "multi_order_transfer",
        group.id,
        file_url,
        TRANSFER_RECEIPT,
        expected_amount=group.total_to_pay,
        expected_date=group.placed_at or datetime.now(timezone.utc),
        expected_recipient=expected_recipient,
    )
    if record.status == "preapproved":
        matched = match_receiver_account(record.extracted or {}, accounts)
        if matched:
            group.cep_receiver_bank = matched["bank_code"]
        await apply_preapproved_group_transfer(db, record, actor_id=user.id)
        if (record.extracted or {}).get("_same_bank"):
            schedule_admin_transfer_review(
                str(group.id),
                group.total_to_pay,
                user.name,
                "Mismo banco: verifica el ingreso en tu estado de cuenta.",
            )
        return {
            "payment_status": "approved",
            "cep_status": "preapproved",
            "message": (
                "Pago preaprobado. Los negocios ya pueden preparar tu pedido; "
                "a las 9:30 se confirmará con Banxico."
            ),
        }
    if record.status == "pending_cep":
        group.cep_status = "pending_cep"
        await db.commit()
        return {
            "payment_status": "pending",
            "cep_status": "pending_cep",
            "message": record.summary or (
                "Tu comprobante quedó pendiente. Banxico valida de 09:30 a 23:00; "
                "lo validaremos automáticamente al abrir."
            ),
        }
    if record.status == "review":
        group.cep_status = "review"
        await db.commit()
        reason = record.summary or "Pago en revisión."
        issues = record.issues or []
        if issues:
            reason = f"{reason} {issues[0]}"
        schedule_admin_transfer_review(
            str(group.id), group.total_to_pay, user.name, reason
        )
        try:
            timeout_min = int(
                await get_setting_value(db, "RECEIPT_REVIEW_TIMEOUT_MIN", "30")
            )
        except (TypeError, ValueError):
            timeout_min = 30
        return {
            "payment_status": "pending",
            "cep_status": "review",
            "message": (
                "Tu pedido quedó en revisión de pago. "
                "El administrador debe confirmar tu transferencia. "
                f"Si no se confirma en los próximos {timeout_min} minutos, "
                "el pedido se cancelará y no se te cobrará."
            ),
        }
    if record.status != "high":
        group.cep_status = "review"
        await db.commit()
        issues = record.issues or []
        detail = record.error or (str(issues[0]) if issues else "")
        raise HTTPException(
            status_code=422,
            detail=detail
            or "No se pudo confirmar la transferencia con Banxico. "
            "Revisa que el comprobante sea legible o captura la clave de rastreo.",
        )
    extracted = record.extracted or {}
    validation = extracted.get("validation") or {}
    details = validation.get("cepDetails") or {}
    key = str(
        extracted.get("trackingKey") or details.get("trackingKey") or ""
    ).strip()
    if not key:
        raise HTTPException(
            status_code=422,
            detail=(
                "No se pudo leer la clave de rastreo del comprobante. "
                "Captúrala manualmente para validar tu pago."
            ),
        )
    sender_bank = extracted.get("senderBank") or details.get("senderBank")
    await _apply_group_cep_payment(
        db,
        group,
        user.id,
        tracking_key=key,
        sender_bank=sender_bank,
        receiver_bank=receiver_bank,
        cep_payload=extracted,
    )
    return {
        "payment_status": "approved",
        "cep_status": "valid",
        "message": "Pago validado por Banxico. Los negocios ya pueden preparar tu pedido.",
    }


async def apply_preapproved_group_transfer(
    db: AsyncSession,
    record: ReceiptValidation,
    *,
    actor_id=None,
) -> None:
    group = await db.get(OrderGroup, record.entity_id)
    if not group or group.payment_status == "approved":
        return
    extracted = record.extracted or {}
    now = datetime.now(timezone.utc)
    group.cep_status = "preapproved"
    group.cep_validated_at = now
    group.payment_status = "approved"
    group.cep_payload = {
        **(group.cep_payload or {}),
        "preapproved": True,
        "reason": extracted.get("_fallback_reason"),
        "same_bank": bool(extracted.get("_same_bank")),
    }
    orders = await _group_children(db, group.id)
    for order in orders:
        order.payment_status = "approved"
        order.cep_status = "preapproved"
        order.cep_validated_at = now
    await log_action(
        db,
        actor_id,
        "transfer.cep_preapproved",
        "order_group",
        group.id,
        {
            "total": str(group.total_to_pay),
            "same_bank": bool(extracted.get("_same_bank")),
        },
    )
    await db.commit()
    await _schedule_group_release(orders)


async def settle_group_transfer(
    db: AsyncSession,
    record: ReceiptValidation,
    approved: bool,
    *,
    actor_id=None,
) -> None:
    group = await db.get(OrderGroup, record.entity_id)
    if not group:
        return
    if not approved:
        if group.payment_status == "approved":
            await charge_failed_group_transfer(
                db,
                record,
                "El administrador rechazó el comprobante.",
            )
            return
        if group.status != "cancelled":
            await _cancel_pending_group_resources(
                db, group, "Pago rechazado por el administrador."
            )
        group.cep_status = "rejected"
        customer = await db.get(User, group.user_id)
        await _notify_group_failed(
            db, customer, group, Decimal("0"), cancelled=True
        )
        return
    if group.cep_status == "valid" and group.payment_status == "approved":
        return
    already_paid = group.payment_status == "approved"
    extracted = record.extracted or {}
    details = (extracted.get("validation") or {}).get("cepDetails") or {}
    key = str(
        extracted.get("trackingKey") or details.get("trackingKey") or ""
    ).strip()
    now = datetime.now(timezone.utc)
    if key:
        duplicate_group = await db.scalar(
            select(OrderGroup.id).where(
                OrderGroup.transfer_tracking_key == key,
                OrderGroup.id != group.id,
            )
        )
        duplicate_order = await db.scalar(
            select(Order.id).where(Order.transfer_tracking_key == key)
        )
        if not duplicate_group and not duplicate_order:
            group.transfer_tracking_key = key
    group.cep_status = "valid"
    group.cep_validated_at = now
    group.cep_sender_bank = (
        extracted.get("senderBank")
        or details.get("senderBank")
        or group.cep_sender_bank
    )
    group.cep_receiver_bank = (
        details.get("receiverBank") or group.cep_receiver_bank
    )
    group.payment_status = "approved"
    orders = await _group_children(db, group.id)
    for order in orders:
        order.payment_status = "approved"
        order.cep_status = "valid"
        order.cep_validated_at = now
    if actor_id:
        await log_action(
            db,
            actor_id,
            "transfer.cep_approved",
            "order_group",
            group.id,
            {"total": str(group.total_to_pay)},
        )
    await db.commit()
    if not already_paid:
        await _schedule_group_release(orders)


async def charge_failed_group_transfer(
    db: AsyncSession,
    record: ReceiptValidation,
    reason: str,
) -> None:
    group = await db.get(OrderGroup, record.entity_id)
    if not group:
        return
    extracted = dict(record.extracted or {})
    if extracted.get("charged_to_balance") is not None:
        record.status = "failed"
        return
    customer = await db.get(User, group.user_id)
    orders = await _group_children(db, group.id)
    fulfilled = any(
        order.status in ("preparing", "ready", "in_delivery", "delivered")
        for order in orders
    )
    if not fulfilled:
        if group.status != "cancelled":
            await _cancel_pending_group_resources(
                db, group, "Pago no confirmado por Banxico."
            )
        group.cep_status = "failed"
        group.cep_payload = {
            **(group.cep_payload or {}),
            "failed_reason": reason,
            "charged_to_balance": False,
        }
        extracted["charged_to_balance"] = False
        record.status = "failed"
        record.summary = "Pago no confirmado. El pedido se canceló sin cargo."
        record.extracted = extracted
        await db.commit()
        await _notify_group_failed(
            db, customer, group, Decimal("0"), cancelled=True
        )
        await notify_admin_transfer_failed(
            str(group.id),
            group.total_to_pay,
            customer.name if customer else "Cliente",
            reason,
            charged=False,
        )
        return
    amount = Decimal(group.total or 0)
    charged = bool(customer and amount > 0)
    if charged:
        customer.pending_balance = (customer.pending_balance or Decimal("0")) + amount
        extracted["charged_to_balance"] = True
        extracted["charged_amount"] = str(amount)
    else:
        extracted["charged_to_balance"] = False
    group.cep_status = "failed"
    group.cep_payload = {
        **(group.cep_payload or {}),
        "failed_reason": reason,
        "charged_to_balance": charged,
    }
    record.status = "failed"
    record.summary = (
        "Banxico no confirmó el pago. El monto se cargó al saldo del cliente."
        if charged
        else "Banxico no confirmó el pago. No se pudo cargar al cliente."
    )
    record.extracted = extracted
    await db.commit()
    await _notify_group_failed(
        db, customer, group, amount, cancelled=False
    )
    await notify_admin_transfer_failed(
        str(group.id),
        amount,
        customer.name if customer else "Cliente",
        reason,
        charged=charged,
    )


async def cancel_unpaid_group_transfer(
    db: AsyncSession,
    group: OrderGroup,
    reason: str,
) -> None:
    if group.status != "cancelled":
        await _cancel_pending_group_resources(db, group, reason)
    group.cep_status = "expired"
    await db.commit()
    customer = await db.get(User, group.user_id)
    await _notify_group_failed(
        db, customer, group, Decimal("0"), cancelled=True
    )
    await notify_admin_transfer_failed(
        str(group.id),
        group.total_to_pay,
        customer.name if customer else "Cliente",
        reason,
        charged=False,
    )
