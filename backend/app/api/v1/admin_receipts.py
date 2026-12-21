from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.appointment import Appointment
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.rental_booking import RentalBooking
from app.models.user_membership import UserMembership
from app.models.membership_plan import MembershipPlan
from app.models.receipt_validation import ReceiptValidation
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services import recarga_service
from app.services.multi_order_payment_service import (
    apply_preapproved_group_transfer,
    settle_group_transfer,
)
from app.services.order_transfer_service import (
    apply_preapproved_transfer,
    settle_order_transfer,
)
from app.services.balance_payment_service import settle_balance_payment_record
from app.services.receipt_validation_service import revalidate_receipt
from app.services.affiliation_qr_service import send_affiliation_qr_email
from app.services.push_service import schedule_appointment_paid

router = APIRouter()

ENTITY_LABELS = {
    "mandado_prepayment": "Prepago de mandado",
    "mandado_purchase": "Ticket de compra de mandado",
    "reservation_deposit": "Depósito de reservación",
    "appointment_payment": "Pago de cita",
    "rental_payment": "Pago de renta o alojamiento",
    "affiliation_payment": "Afiliación anual",
    "order_transfer": "Transferencia de pedido",
    "multi_order_transfer": "Transferencia de pedido multinegocio",
    "recarga_transfer": "Transferencia de recarga",
    "balance_payment": "Pago de saldo pendiente",
    "membership_payment": "Membresía de envíos",
}
KIND_LABELS = {
    "purchase_receipt": "Ticket de compra",
    "transfer_receipt": "Transferencia",
}
STATUS_LABELS = {
    "high": "Se puede aprobar",
    "preapproved": "Preaprobado por Gemini",
    "pending_cep": "Pendiente de Banxico",
    "review": "Revisar",
    "low": "Revisar a fondo",
    "approved": "Aprobado",
    "rejected": "Rechazado",
    "failed": "Falló la confirmación",
}


def _uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Identificador inválido") from exc


def _whatsapp_number(phone: str | None) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        return "52" + digits
    if len(digits) == 13 and digits.startswith("521"):
        return "52" + digits[3:]
    return digits


def _row(record: ReceiptValidation, context: dict | None = None) -> dict:
    return {
        "id": str(record.id),
        "entity_type": record.entity_type,
        "entity_label": ENTITY_LABELS.get(record.entity_type, record.entity_type),
        "entity_id": str(record.entity_id),
        "entity_context": context,
        "file_url": record.file_url,
        "expected_kind": record.expected_kind,
        "expected_kind_label": KIND_LABELS.get(record.expected_kind, record.expected_kind),
        "expected_amount": str(record.expected_amount) if record.expected_amount is not None else None,
        "plan_months": record.plan_months,
        "expected_date": record.expected_date.isoformat() if record.expected_date else None,
        "expected_recipient": record.expected_recipient,
        "document_type": record.document_type,
        "confidence": record.confidence,
        "status": record.status,
        "status_label": STATUS_LABELS.get(record.status, record.status),
        "extracted": record.extracted or {},
        "issues": record.issues or [],
        "summary": record.summary,
        "provider": record.provider,
        "model": record.model,
        "error": record.error,
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }


@router.get("/receipts")
async def list_receipts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    result = await db.execute(
        select(ReceiptValidation)
        .order_by(ReceiptValidation.created_at.desc())
        .limit(300)
    )
    records = list(result.scalars().all())
    contexts: dict[str, dict] = {}
    for record in records:
        if record.entity_type == "rental_payment":
            context = await _rental_context(db, record)
            if context:
                contexts[str(record.id)] = context
        elif record.entity_type == "membership_payment":
            context = await _membership_context(db, record)
            if context:
                contexts[str(record.id)] = context
    return [_row(row, contexts.get(str(row.id))) for row in records]


async def _membership_context(db: AsyncSession, record: ReceiptValidation) -> dict | None:
    membership = await db.get(UserMembership, record.entity_id)
    if not membership:
        return None
    user = await db.get(User, membership.user_id)
    plan = await db.get(MembershipPlan, membership.plan_id)
    return {
        "membership_id": str(membership.id),
        "user_name": user.name if user else "",
        "user_email": user.email if user else "",
        "plan_name": plan.name if plan else "",
        "status": membership.status,
        "price_paid": str(membership.price_paid or 0),
        "ends_at": membership.ends_at.isoformat() if membership.ends_at else None,
    }


async def _rental_context(db: AsyncSession, record: ReceiptValidation) -> dict | None:
    booking = await db.get(RentalBooking, record.entity_id)
    if not booking:
        return None
    restaurant = await db.get(Restaurant, booking.restaurant_id)
    return {
        "booking_id": str(booking.id),
        "kind": booking.booking_kind or "rental",
        "client_name": booking.client_name,
        "client_phone": booking.client_phone,
        "restaurant_name": restaurant.name if restaurant else None,
        "start_at": booking.start_at.isoformat() if booking.start_at else None,
        "end_at": booking.end_at.isoformat() if booking.end_at else None,
        "status": booking.status,
        "payment_mode": booking.payment_mode,
        "payment_status": booking.payment_status,
    }


@router.get("/receipts/{receipt_id}/contact")
async def receipt_contact(
    receipt_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    record = await db.get(ReceiptValidation, _uuid(receipt_id))
    if not record:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")
    if record.entity_type not in ("order_transfer", "multi_order_transfer"):
        raise HTTPException(
            status_code=400, detail="Este comprobante no es de un pedido"
        )
    if record.entity_type == "multi_order_transfer":
        group = await db.get(OrderGroup, record.entity_id)
        if not group:
            raise HTTPException(status_code=404, detail="Pedido no encontrado")
        customer = await db.get(User, group.user_id) if group.user_id else None
        return {
            "name": customer.name if customer else "cliente",
            "phone": _whatsapp_number(customer.phone if customer else None),
            "order_id": str(group.id),
            "order_short": str(group.id)[:8].upper(),
            "amount": str(group.total_to_pay or 0),
            "status": record.status,
        }
    order = await db.get(Order, record.entity_id)
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    customer = await db.get(User, order.user_id) if order.user_id else None
    return {
        "name": customer.name if customer else "cliente",
        "phone": _whatsapp_number(customer.phone if customer else None),
        "order_id": str(order.id),
        "order_short": str(order.id)[:8].upper(),
        "amount": str(order.total_to_pay or 0),
        "status": record.status,
    }


@router.post("/receipts/{receipt_id}/revalidate")
async def revalidate(
    receipt_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    record = await db.get(ReceiptValidation, _uuid(receipt_id))
    if not record:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")
    record = await revalidate_receipt(db, record)
    if record.entity_type == "order_transfer":
        if record.status == "high":
            await settle_order_transfer(
                db, record, True, actor_id=current_user.id
            )
        elif record.status == "preapproved":
            await apply_preapproved_transfer(
                db, record, actor_id=current_user.id
            )
        await db.commit()
    elif record.entity_type == "multi_order_transfer":
        if record.status == "high":
            await settle_group_transfer(
                db, record, True, actor_id=current_user.id
            )
        elif record.status == "preapproved":
            await apply_preapproved_group_transfer(
                db, record, actor_id=current_user.id
            )
        await db.commit()
    elif record.entity_type == "balance_payment" and record.status == "high":
        await settle_balance_payment_record(db, record, True)
        await db.commit()
    elif record.entity_type == "recarga_transfer":
        if record.status in ("high", "preapproved"):
            await _settle_recarga(db, record, True)
        await db.commit()
    elif record.entity_type == "membership_payment":
        if record.status in ("high", "preapproved"):
            from app.services import membership_service

            await membership_service.sync_receipt(db, record, True)
        await db.commit()
    return _row(record)


async def _settle_recarga(
    db: AsyncSession, record: ReceiptValidation, approved: bool
) -> None:
    await recarga_service.settle_transfer_receipt(db, record, approved=approved)


async def _settle_entity(db: AsyncSession, record: ReceiptValidation, approved: bool) -> bool:
    if record.entity_type == "appointment_payment":
        await _settle_appointment(db, record, approved)
    elif record.entity_type == "rental_payment":
        await _settle_rental(db, record, approved)
    elif record.entity_type == "affiliation_payment":
        return await _settle_affiliation(db, record, approved)
    elif record.entity_type == "order_transfer":
        await settle_order_transfer(db, record, approved)
    elif record.entity_type == "multi_order_transfer":
        await settle_group_transfer(db, record, approved)
    elif record.entity_type == "balance_payment":
        await settle_balance_payment_record(db, record, approved)
    elif record.entity_type == "recarga_transfer":
        await _settle_recarga(db, record, approved)
    elif record.entity_type == "membership_payment":
        from app.services import membership_service

        await membership_service.sync_receipt(db, record, approved)
    return False


async def _settle_appointment(db: AsyncSession, record: ReceiptValidation, approved: bool) -> None:
    appointment = await db.get(Appointment, record.entity_id)
    if not appointment:
        return
    if approved:
        appointment.receipt_status = "approved"
        appointment.payment_status = (
            "paid" if appointment.payment_mode == "full" else "deposit_paid"
        )
        appointment.paid_at = datetime.now(timezone.utc)
        schedule_appointment_paid(str(appointment.id))
    else:
        appointment.receipt_status = "rejected"
        appointment.payment_status = "proof_rejected"
        appointment.paid_at = None


async def _settle_rental(db: AsyncSession, record: ReceiptValidation, approved: bool) -> None:
    booking = await db.get(RentalBooking, record.entity_id)
    if not booking:
        return
    if approved:
        booking.receipt_status = "approved"
        booking.payment_status = (
            "paid" if booking.payment_mode == "full" else "deposit_paid"
        )
        booking.paid_at = datetime.now(timezone.utc)
    else:
        booking.receipt_status = "rejected"
        booking.payment_status = "proof_rejected"
        booking.paid_at = None


async def _settle_affiliation(db: AsyncSession, record: ReceiptValidation, approved: bool) -> bool:
    restaurant = await db.get(Restaurant, record.entity_id)
    if not restaurant:
        return False
    extracted = dict(record.extracted or {})
    months = int(record.plan_months or 12)
    days = 365 if months == 12 else months * 30
    newly_applied = False
    if approved:
        if not extracted.get("applied"):
            base = date.today()
            current = restaurant.affiliation_expires_at
            if current and current >= base:
                base = current
            extracted["previous_expires_at"] = current.isoformat() if current else None
            restaurant.affiliation_expires_at = base + timedelta(days=days)
            restaurant.affiliation_reminder_on = None
            extracted["applied"] = True
            extracted["applied_months"] = months
            newly_applied = True
    else:
        if extracted.get("applied"):
            previous = extracted.get("previous_expires_at")
            restaurant.affiliation_expires_at = date.fromisoformat(previous) if previous else None
            restaurant.affiliation_reminder_on = None
            extracted["applied"] = False
    record.extracted = extracted
    return newly_applied


@router.post("/receipts/{receipt_id}/approve")
async def approve_receipt(
    receipt_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    record = await db.get(ReceiptValidation, _uuid(receipt_id))
    if not record:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")
    record.status = "approved"
    newly_affiliated = await _settle_entity(db, record, True)
    await db.commit()
    await db.refresh(record)
    row = _row(record)
    if newly_affiliated:
        restaurant = await db.get(Restaurant, record.entity_id)
        if restaurant:
            sent, detail = await send_affiliation_qr_email(db, restaurant)
            row["qr_email_sent"] = sent
            row["qr_email_detail"] = None if sent else detail
    return row


@router.post("/receipts/{receipt_id}/reject")
async def reject_receipt(
    receipt_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    record = await db.get(ReceiptValidation, _uuid(receipt_id))
    if not record:
        raise HTTPException(status_code=404, detail="Comprobante no encontrado")
    record.status = "rejected"
    await _settle_entity(db, record, False)
    await db.commit()
    await db.refresh(record)
    return _row(record)
