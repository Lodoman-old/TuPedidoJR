from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.delivery_person import DeliveryPerson
from app.models.mandado import Mandado
from app.models.user import User
from app.schemas.delivery import DeliveryConfirmIn
from app.schemas.mandado import (
    MandadoCreate,
    MandadoEstimateOut,
    MandadoEstimateRequest,
    MandadoFail,
    MandadoOut,
    MandadoPaymentPolicyOut,
    MandadoPaymentPolicyRequest,
    MandadoPaymentProof,
    MandadoPickupUpdate,
    MandadoPurchase,
    MandadoTrackingOut,
)
from app.services.mandado_service import calculate_mandado_fees
from app.services.courier_limits import ensure_can_accept
from app.services.push_service import (
    schedule_mandado_status,
    schedule_new_mandado,
)
from app.services.receipt_validation_service import schedule_receipt_validation
from app.services.rounding import round_half_down
from app.services.tracking_service import build_mandado_tracking
from app.services.trust_service import mandado_payment_policy

router = APIRouter()


async def _get_setting_value(db: AsyncSession, key: str, default: str) -> str:
    from app.models.setting import Setting
    result = await db.execute(select(Setting).where(Setting.key == key))
    s = result.scalar_one_or_none()
    return s.value if s else default


@router.post("", response_model=MandadoOut, status_code=status.HTTP_201_CREATED)
async def create_mandado(
    body: MandadoCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.is_guest and not current_user.phone_verified:
        raise HTTPException(
            status_code=403,
            detail="Confirma tu teléfono por WhatsApp antes de pedir un mandado.",
        )
    # Fees are shared with the public estimate endpoint so the preview and the
    # created mandado always match.
    # Los cálculos del mandado se manejan sin decimales.
    budget = round_half_down(body.estimated_budget)
    fees = await calculate_mandado_fees(
        db,
        budget,
        body.delivery_location.lat,
        body.delivery_location.lng,
        pickup_lat=body.pickup_location.lat if body.pickup_location else None,
        pickup_lng=body.pickup_location.lng if body.pickup_location else None,
    )
    delivery_fee = fees["delivery_fee"]
    risk_fee = fees["risk_fee"]
    platform_fee = fees["platform_fee"]
    estimated_total = fees["estimated_total"]

    payment_method = body.payment_method
    if payment_method == "mp":
        mp_enabled = (await _get_setting_value(db, "MP_ENABLED", "false")).lower() == "true"
        if not mp_enabled:
            raise HTTPException(
                status_code=400,
                detail="Mercado Pago está deshabilitado por el momento. Paga en efectivo al recibir.",
            )
    elif payment_method == "transfer":
        transfer_enabled = (await _get_setting_value(db, "TRANSFER_ENABLED", "false")).lower() == "true"
        if not transfer_enabled:
            raise HTTPException(
                status_code=400,
                detail="La transferencia está deshabilitada por el momento. Paga en efectivo al recibir.",
            )
    elif payment_method != "cash":
        raise HTTPException(status_code=400, detail="Método de pago no válido")

    policy = await mandado_payment_policy(db, current_user, budget)
    if policy["requires_prepayment"] and payment_method == "cash":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Para compras de ${policy['threshold']:.2f} o más se requiere "
                "pago por transferencia antes de publicar el mandado. "
                "Si ya tienes buen historial, el sistema te permite pagar en efectivo."
            ),
        )

    prepayment_required = policy["requires_prepayment"] or payment_method != "cash"
    mandado = Mandado(
        user_id=current_user.id,
        description=body.description,
        estimated_budget=budget,
        delivery_fee=delivery_fee,
        delivery_fee_estimated=delivery_fee,
        delivery_fee_final=delivery_fee if body.pickup_location else None,
        distance_km_estimated=fees.get("distance_km"),
        distance_km_final=fees.get("distance_km") if body.pickup_location else None,
        pickup_address=(body.pickup_address or "").strip() or None,
        pickup_location=(
            f"SRID=4326;POINT({body.pickup_location.lng} {body.pickup_location.lat})"
            if body.pickup_location else None
        ),
        pickup_confirmed_at=datetime.now(timezone.utc) if body.pickup_location else None,
        risk_fee=risk_fee,
        platform_fee=platform_fee,
        estimated_total=estimated_total,
        payment_method=payment_method,
        payment_status="pending",
        prepayment_required=prepayment_required,
        prepayment_proof_url=body.payment_proof_url,
        status="pending_payment" if prepayment_required else "pending",
        delivery_address=body.delivery_address,
        delivery_location=f"SRID=4326;POINT({body.delivery_location.lng} {body.delivery_location.lat})",
    )
    db.add(mandado)
    await db.commit()
    await db.refresh(mandado)
    if not prepayment_required:
        schedule_new_mandado(str(mandado.id))
    return mandado


@router.patch("/{mandado_id}/payment-proof", response_model=MandadoOut)
async def upload_mandado_payment_proof(
    mandado_id: str,
    body: MandadoPaymentProof,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes editar este mandado")
    if not mandado.prepayment_required:
        raise HTTPException(status_code=400, detail="Este mandado no requiere prepago")
    if mandado.payment_status == "paid":
        raise HTTPException(status_code=400, detail="El pago ya fue confirmado")
    mandado.prepayment_proof_url = body.proof_url
    await db.commit()
    await db.refresh(mandado)
    schedule_receipt_validation(
        "mandado_prepayment",
        str(mandado.id),
        mandado.prepayment_proof_url,
        "transfer_receipt",
        mandado.estimated_budget,
        datetime.now(timezone.utc),
    )
    return mandado


@router.post("/{mandado_id}/pickup", response_model=MandadoOut)
async def confirm_mandado_pickup(
    mandado_id: str,
    body: MandadoPickupUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    dp_result = await db.execute(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    dp = dp_result.scalar_one_or_none()
    if not dp:
        raise HTTPException(status_code=403, detail="Solo repartidores pueden confirmar la tienda")
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.delivery_person_id != dp.id:
        raise HTTPException(status_code=403, detail="No eres el repartidor asignado")
    if mandado.status not in ("accepted", "buying"):
        raise HTTPException(status_code=400, detail="Estado inválido para confirmar la tienda")
    if mandado.pickup_confirmed_at:
        raise HTTPException(status_code=400, detail="La tienda ya fue confirmada")

    coords = await db.execute(
        text(
            "SELECT ST_Y(delivery_location::geometry) AS lat, "
            "ST_X(delivery_location::geometry) AS lng FROM mandados WHERE id = :id"
        ),
        {"id": mandado.id},
    )
    delivery = coords.mappings().first()
    if not delivery or delivery["lat"] is None:
        raise HTTPException(status_code=400, detail="La dirección de entrega no es válida")

    fees = await calculate_mandado_fees(
        db,
        mandado.estimated_budget,
        float(delivery["lat"]),
        float(delivery["lng"]),
        pickup_lat=body.pickup_location.lat,
        pickup_lng=body.pickup_location.lng,
    )
    final_fee = fees["delivery_fee"]
    final_km = fees.get("distance_km")
    estimated = mandado.delivery_fee_estimated or mandado.delivery_fee or Decimal("0")
    difference = (Decimal(final_fee) - Decimal(estimated)).quantize(Decimal("0.01"))
    tolerance = max(Decimal("10.00"), (Decimal(estimated) * Decimal("0.10")).quantize(Decimal("0.01")))

    mandado.pickup_address = body.pickup_address.strip()
    mandado.pickup_location = (
        f"SRID=4326;POINT({body.pickup_location.lng} {body.pickup_location.lat})"
    )
    mandado.pickup_confirmed_at = datetime.now(timezone.utc)
    mandado.delivery_fee_final = final_fee
    mandado.distance_km_final = final_km
    mandado.fee_adjustment_amount = difference
    if difference > tolerance:
        mandado.fee_adjustment_status = "pending_customer"
    elif difference < 0:
        mandado.delivery_fee = final_fee
        mandado.estimated_total = (mandado.estimated_total or Decimal("0")) + difference
        mandado.fee_adjustment_status = "refund_pending"
    else:
        mandado.fee_adjustment_status = "absorbed"
    await db.commit()
    await db.refresh(mandado)
    if mandado.fee_adjustment_status == "pending_customer":
        from app.services.push_service import schedule_mandado_fee_adjustment
        schedule_mandado_fee_adjustment(str(mandado.id))
    return mandado


@router.post("/{mandado_id}/fee-adjustment/approve", response_model=MandadoOut)
async def approve_mandado_fee_adjustment(
    mandado_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes autorizar este ajuste")
    if mandado.fee_adjustment_status != "pending_customer":
        raise HTTPException(status_code=400, detail="No hay ajuste pendiente")
    extra = Decimal(mandado.fee_adjustment_amount or 0)
    mandado.delivery_fee = mandado.delivery_fee_final or mandado.delivery_fee
    mandado.estimated_total = (mandado.estimated_total or Decimal("0")) + extra
    mandado.fee_adjustment_status = "approved"
    mandado.fee_customer_responded_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(mandado)
    return mandado


@router.post("/{mandado_id}/fee-adjustment/reject", response_model=MandadoOut)
async def reject_mandado_fee_adjustment(
    mandado_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes rechazar este ajuste")
    if mandado.fee_adjustment_status != "pending_customer":
        raise HTTPException(status_code=400, detail="No hay ajuste pendiente")
    mandado.fee_adjustment_status = "rejected"
    mandado.status = "cancelled"
    mandado.cancelled_at = datetime.now(timezone.utc)
    mandado.fee_customer_responded_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(mandado)
    from app.services.push_service import schedule_mandado_status
    schedule_mandado_status(str(mandado.id), "cancelled")
    return mandado


@router.post("/estimate", response_model=MandadoEstimateOut)
async def estimate_mandado(
    body: MandadoEstimateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    fees = await calculate_mandado_fees(
        db,
        round_half_down(body.estimated_budget),
        body.delivery_location.lat,
        body.delivery_location.lng,
        pickup_lat=body.pickup_location.lat if body.pickup_location else None,
        pickup_lng=body.pickup_location.lng if body.pickup_location else None,
    )
    return MandadoEstimateOut(**fees)


@router.post("/payment-policy", response_model=MandadoPaymentPolicyOut)
async def payment_policy(
    body: MandadoPaymentPolicyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await mandado_payment_policy(db, current_user, round_half_down(body.estimated_budget))


@router.get("", response_model=list[MandadoOut])
async def list_mandados(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    dp_result = await db.execute(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    dp = dp_result.scalar_one_or_none()

    if dp:
        # Delivery person sees available mandados + their own accepted ones
        stmt = (
            select(Mandado)
            .where(
                (Mandado.delivery_person_id == dp.id) |
                ((Mandado.status == "pending") & (Mandado.delivery_person_id.is_(None)))
            )
            .order_by(Mandado.created_at.desc())
        )
    else:
        # Regular user sees their own mandados
        stmt = (
            select(Mandado)
            .where(Mandado.user_id == current_user.id)
            .order_by(Mandado.created_at.desc())
        )
    result = await db.execute(stmt)
    return result.scalars().all()


@router.get("/{mandado_id}", response_model=MandadoOut)
async def get_mandado(
    mandado_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.user_id != current_user.id and not current_user.is_superuser:
        dp_result = await db.execute(
            select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
        )
        dp = dp_result.scalar_one_or_none()
        if not dp or mandado.delivery_person_id != dp.id:
            raise HTTPException(status_code=403, detail="No tienes acceso a este mandado")
    return mandado


@router.get("/{mandado_id}/tracking", response_model=MandadoTrackingOut)
async def get_mandado_tracking(
    mandado_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")

    if mandado.user_id != current_user.id and not current_user.is_superuser:
        dp_result = await db.execute(
            select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
        )
        dp = dp_result.scalar_one_or_none()
        if not dp or mandado.delivery_person_id != dp.id:
            raise HTTPException(status_code=403, detail="No tienes acceso a este mandado")

    return await build_mandado_tracking(db, mandado)


@router.patch("/{mandado_id}/accept", response_model=MandadoOut)
async def accept_mandado(
    mandado_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    dp_result = await db.execute(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    dp = dp_result.scalar_one_or_none()
    if not dp:
        raise HTTPException(status_code=403, detail="Solo repartidores pueden aceptar mandados")
    if not dp.is_mandadero:
        raise HTTPException(status_code=403, detail="No eres repartidor de mandados")

    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.status != "pending":
        raise HTTPException(status_code=400, detail="Mandado no está pendiente")

    await ensure_can_accept(db, dp)

    from datetime import datetime, timezone
    mandado.delivery_person_id = dp.id
    mandado.status = "accepted"
    mandado.accepted_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(mandado)
    schedule_mandado_status(str(mandado.id), "accepted")
    return mandado


@router.patch("/{mandado_id}/purchase", response_model=MandadoOut)
async def purchase_mandado(
    mandado_id: str,
    body: MandadoPurchase,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    dp_result = await db.execute(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    dp = dp_result.scalar_one_or_none()
    if not dp:
        raise HTTPException(status_code=403, detail="Solo repartidores pueden marcar compra")

    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.delivery_person_id != dp.id:
        raise HTTPException(status_code=403, detail="No eres el repartidor asignado")
    if mandado.status not in ("accepted", "buying"):
        raise HTTPException(status_code=400, detail="Estado inválido para marcar compra")
    if not mandado.pickup_confirmed_at:
        raise HTTPException(
            status_code=400,
            detail="Primero confirma la tienda y calcula el envío real.",
        )
    if mandado.fee_adjustment_status == "pending_customer":
        raise HTTPException(
            status_code=400,
            detail="El cliente debe autorizar el ajuste de envío antes de comprar.",
        )
    if mandado.prepayment_required and mandado.advance_status != "delivered":
        raise HTTPException(
            status_code=400,
            detail="El adelanto todavía no se entregó al repartidor. Espera la confirmación del admin.",
        )

    from datetime import datetime, timezone
    mandado.product_total = round_half_down(body.product_total)
    mandado.receipt_photo_url = body.receipt_photo_url
    mandado.status = "purchased"
    mandado.purchased_at = datetime.now(timezone.utc)
    if mandado.prepayment_required:
        mandado.advance_status = "used"
        mandado.advance_difference = round_half_down(
            mandado.product_total - (mandado.advance_amount or 0)
        )
    await db.commit()
    await db.refresh(mandado)
    schedule_receipt_validation(
        "mandado_purchase",
        str(mandado.id),
        mandado.receipt_photo_url,
        "purchase_receipt",
        mandado.product_total,
        datetime.now(timezone.utc),
    )
    schedule_mandado_status(str(mandado.id), "purchased")
    return mandado


@router.patch("/{mandado_id}/fail", response_model=MandadoOut)
async def fail_mandado(
    mandado_id: str,
    body: MandadoFail,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    dp_result = await db.execute(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    dp = dp_result.scalar_one_or_none()
    if not dp:
        raise HTTPException(status_code=403, detail="Solo repartidores pueden reportar")
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.delivery_person_id != dp.id:
        raise HTTPException(status_code=403, detail="No eres el repartidor asignado")
    if mandado.status not in ("accepted", "buying", "purchased"):
        raise HTTPException(status_code=400, detail="El mandado ya no se puede reportar")

    from app.services.incident_service import report_mandado_failure

    await report_mandado_failure(
        db, mandado, dp,
        reason_code=body.reason_code,
        notes=body.notes,
        photo_url=body.photo_url,
        lat=body.lat,
        lng=body.lng,
    )
    await db.commit()
    await db.refresh(mandado)
    schedule_mandado_status(str(mandado.id), "delivery_failed")
    return mandado


@router.patch("/{mandado_id}/deliver", response_model=MandadoOut)
async def deliver_mandado(
    mandado_id: str,
    body: DeliveryConfirmIn | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    dp_result = await db.execute(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    dp = dp_result.scalar_one_or_none()
    if not dp:
        raise HTTPException(status_code=403, detail="Solo repartidores pueden marcar entrega")

    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.delivery_person_id != dp.id:
        raise HTTPException(status_code=403, detail="No eres el repartidor asignado")
    if mandado.status != "purchased":
        raise HTTPException(status_code=400, detail="Debes marcar como comprado primero")

    from app.services.geofence_service import ensure_delivery_near_entity

    await ensure_delivery_near_entity(
        db,
        dp,
        "mandados",
        mandado.id,
        lat=body.lat if body else None,
        lng=body.lng if body else None,
        label="la dirección de entrega del mandado",
    )

    from datetime import datetime, timezone
    mandado.status = "completed"
    mandado.payment_status = "paid"
    mandado.delivered_at = datetime.now(timezone.utc)

    # Final total uses actual product_total if available, else estimated_budget
    actual_products = round_half_down(mandado.product_total or mandado.estimated_budget)
    mandado.final_total = round_half_down(
        actual_products + mandado.delivery_fee + mandado.risk_fee + mandado.platform_fee
    )
    if (
        mandado.prepayment_required
        and mandado.advance_status == "used"
        and (mandado.advance_difference or 0) == 0
    ):
        mandado.advance_status = "settled"
        mandado.advance_settled_at = datetime.now(timezone.utc)

    # If cash payment, accumulate platform debt
    if mandado.payment_method == "cash":
        dp.pending_platform_debt = (dp.pending_platform_debt or 0) + mandado.platform_fee

    await db.commit()
    await db.refresh(mandado)
    schedule_mandado_status(str(mandado.id), "completed")
    return mandado


@router.post("/{mandado_id}/cancel", response_model=MandadoOut)
async def cancel_mandado(
    mandado_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
    mandado = result.scalar_one_or_none()
    if not mandado:
        raise HTTPException(status_code=404, detail="Mandado no encontrado")
    if mandado.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes cancelar este mandado")
    if mandado.status not in ("pending", "pending_payment", "accepted"):
        raise HTTPException(status_code=400, detail="Solo se pueden cancelar mandados pendientes o aceptados")

    mandado.status = "cancelled"
    await db.commit()
    await db.refresh(mandado)
    schedule_mandado_status(str(mandado.id), "cancelled")
    return mandado
