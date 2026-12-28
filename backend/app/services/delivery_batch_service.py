"""Aceptación de varios pedidos disponibles en un solo viaje."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.user import User
from app.services.courier_limits import active_service_count, service_limits
from app.services.order_service import get_setting_value
from app.services.push_service import schedule_courier_assigned, schedule_order_status
from app.services.schedule_service import get_timezone


async def _current_peak_bonus(db: AsyncSession) -> Decimal:
    peak_enabled = (
        await get_setting_value(db, "PEAK_BONUS_ENABLED", "false")
    ).lower() == "true"
    if not peak_enabled:
        return Decimal("0")
    try:
        start = datetime.strptime(
            await get_setting_value(db, "PEAK_BONUS_START", "13:00"), "%H:%M"
        ).time()
        end = datetime.strptime(
            await get_setting_value(db, "PEAK_BONUS_END", "15:00"), "%H:%M"
        ).time()
        tz = await get_timezone(db)
        now_local = datetime.now(tz).time()
        inside = (
            start == end
            or (start < end and start <= now_local <= end)
            or (start > end and (now_local >= start or now_local <= end))
        )
        if inside:
            return Decimal(await get_setting_value(db, "PEAK_BONUS_AMOUNT", "5.0"))
    except (TypeError, ValueError):
        pass
    return Decimal("0")


def _validate_order(order: Order, now: datetime) -> bool:
    """Valida un pedido disponible y devuelve si requiere flujo de aprobación."""
    code = f"#{str(order.id)[:8]}"
    if order.delivery_person_id:
        raise HTTPException(
            status_code=409, detail=f"El pedido {code} ya tiene repartidor"
        )
    if order.parent_order_id is not None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"El pedido {code} pertenece a un pedido múltiple; "
                "acéptalo desde la tarjeta del grupo"
            ),
        )
    if order.admin_delivery:
        raise HTTPException(
            status_code=400, detail=f"El pedido {code} lo coordina TuPedidoJR"
        )
    if order.delivery_mode in ("own", "pickup"):
        detail = (
            "es para recoger en el restaurante"
            if order.delivery_mode == "pickup"
            else "lo entrega el propio restaurante"
        )
        raise HTTPException(status_code=400, detail=f"El pedido {code} {detail}")
    if order.delivery_mode != "platform":
        raise HTTPException(
            status_code=400,
            detail=f"El pedido {code} no usa el reparto de TuPedidoJR",
        )
    allowed_statuses = {"awaiting_courier", "ready", "preparing"}
    if order.requires_courier_approval:
        allowed_statuses.update({"pending", "confirmed"})
    if order.status not in allowed_statuses:
        raise HTTPException(
            status_code=400,
            detail=f"El pedido {code} ya no está disponible para reparto",
        )
    if order.requires_courier_approval and order.courier_approval_deadline:
        deadline = order.courier_approval_deadline
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        if now > deadline:
            raise HTTPException(
                status_code=400,
                detail=f"El tiempo para aceptar el pedido {code} ya venció",
            )
    return order.status == "awaiting_courier"


async def accept_orders_batch(
    db: AsyncSession, current_user: User, order_ids: list
) -> dict:
    """Asigna al repartidor varios pedidos disponibles, todo o nada."""
    dp = await db.scalar(
        select(DeliveryPerson)
        .where(DeliveryPerson.user_id == current_user.id)
        .with_for_update()
    )
    if not dp:
        raise HTTPException(status_code=403, detail="No eres repartidor")
    if not dp.is_available:
        raise HTTPException(
            status_code=400, detail="No estás disponible para repartir"
        )

    unique_ids = list(dict.fromkeys(order_ids))
    if not unique_ids:
        raise HTTPException(
            status_code=400, detail="Selecciona al menos un pedido"
        )

    active = await active_service_count(db, dp.id)
    max_services, _warn = await service_limits(db)
    remaining = max_services - active
    if remaining <= 0:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Ya tienes {active} servicios activos. El límite es "
                f"{max_services}. Termina uno antes de aceptar otro."
            ),
        )
    if len(unique_ids) > remaining:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Solo puedes aceptar {remaining} pedido(s) más. "
                f"Tienes {active} de {max_services} servicios activos."
            ),
        )

    rows = (
        await db.execute(
            select(Order)
            .where(Order.id.in_(unique_ids))
            .options(selectinload(Order.items))
            .with_for_update()
        )
    ).scalars().all()
    by_id = {order.id: order for order in rows}
    if len(by_id) != len(unique_ids):
        raise HTTPException(
            status_code=404, detail="Uno de los pedidos ya no está disponible"
        )

    now = datetime.now(timezone.utc)
    validated: list[tuple[Order, bool]] = []
    for order_uuid in unique_ids:
        order = by_id[order_uuid]
        validated.append((order, _validate_order(order, now)))

    bonus = dp.delivery_bonus_per_order or Decimal("0")
    peak = await _current_peak_bonus(db)
    approval_ids: set = set()
    for order, approval_flow in validated:
        order.delivery_person_id = dp.id
        if approval_flow:
            order.status = "preparing"
            approval_ids.add(order.id)
        if order.no_courier_hold:
            order.no_courier_hold = False
            order.no_courier_decision_deadline = None
            order.courier_approval_deadline = None
            if order.status in ("pending", "awaiting_courier"):
                order.status = "preparing"
        extra = bonus + peak
        if extra:
            order.delivery_earnings = (
                order.delivery_earnings or Decimal("0")
            ) + extra

    dp.current_order_id = validated[0][0].id
    await db.commit()

    for order, _approval_flow in validated:
        await db.refresh(order)
        if order.id in approval_ids:
            try:
                from app.main import ws_manager

                await ws_manager.notify_order_status(str(order.id), "preparing")
            except Exception:
                pass
            schedule_order_status(str(order.id), "preparing")
        schedule_courier_assigned(str(order.id))

    return {
        "ok": True,
        "accepted": len(validated),
        "order_ids": [str(order.id) for order, _flow in validated],
    }
