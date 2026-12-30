"""Reasignación de pedidos activos entre repartidores."""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.user import User
from app.services.audit_service import log_action
from app.services.courier_limits import active_service_count, service_limits
from app.services.push_service import schedule_courier_reassigned

TERMINAL_STATUSES = ("delivered", "cancelled", "delivery_failed")
CLOSED_FOR_REASSIGN = ("delivered", "cancelled", "delivery_failed")


async def reassign_order_courier(
    db: AsyncSession,
    order_id: str,
    new_courier_id,
    actor_id,
) -> tuple[Order, list[str]]:
    """Pasa un pedido activo (o su pedido múltiple completo) a otro repartidor."""
    try:
        order_uuid = UUID(str(order_id))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail="Pedido no encontrado") from None

    order = await db.scalar(
        select(Order)
        .where(Order.id == order_uuid)
        .options(selectinload(Order.items))
        .with_for_update()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if order.status in CLOSED_FOR_REASSIGN:
        raise HTTPException(
            status_code=400,
            detail="El pedido ya está cerrado y no se puede reasignar",
        )
    if not order.delivery_person_id:
        raise HTTPException(
            status_code=400, detail="El pedido no tiene repartidor asignado"
        )
    if order.admin_delivery:
        raise HTTPException(
            status_code=400, detail="Este pedido lo coordina TuPedidoJR"
        )
    if order.delivery_mode != "platform":
        raise HTTPException(
            status_code=400,
            detail="Este pedido no se entrega con reparto de TuPedidoJR",
        )

    old_courier_id = order.delivery_person_id
    if str(old_courier_id) == str(new_courier_id):
        raise HTTPException(
            status_code=400, detail="El pedido ya está asignado a ese repartidor"
        )

    old_dp = await db.scalar(
        select(DeliveryPerson)
        .where(DeliveryPerson.id == old_courier_id)
        .with_for_update()
    )
    old_user = await db.get(User, old_dp.user_id) if old_dp else None

    new_dp = await db.scalar(
        select(DeliveryPerson)
        .where(DeliveryPerson.id == new_courier_id)
        .with_for_update()
    )
    if not new_dp:
        raise HTTPException(status_code=404, detail="Repartidor no encontrado")
    new_user = await db.get(User, new_dp.user_id)
    if not new_user or not new_user.is_active:
        raise HTTPException(status_code=400, detail="El repartidor no está activo")
    if not new_dp.is_available:
        raise HTTPException(
            status_code=400, detail="El repartidor no está disponible"
        )

    if order.parent_order_id:
        siblings = list(
            (
                await db.execute(
                    select(Order)
                    .where(Order.parent_order_id == order.parent_order_id)
                    .options(selectinload(Order.items))
                    .order_by(Order.created_at, Order.id)
                    .with_for_update()
                )
            ).scalars().all()
        )
        targets = [
            sibling
            for sibling in siblings
            if sibling.status not in ("delivered", "cancelled", "delivery_failed")
        ]
        if not targets:
            raise HTTPException(
                status_code=400,
                detail="El pedido múltiple ya no tiene pedidos activos",
            )
        if any(
            str(sibling.delivery_person_id) != str(old_courier_id)
            for sibling in targets
        ):
            raise HTTPException(
                status_code=409,
                detail="El pedido múltiple no está completo con un solo repartidor",
            )
    else:
        targets = [order]

    active = await active_service_count(db, new_dp.id)
    max_services, _warn = await service_limits(db)
    if active >= max_services:
        raise HTTPException(
            status_code=400,
            detail=(
                f"El repartidor ya tiene {active} servicios activos. "
                f"El límite es {max_services}."
            ),
        )

    for target in targets:
        target.delivery_person_id = new_dp.id
        if target.status == "awaiting_courier":
            target.status = "preparing"

    if old_dp:
        remaining = await db.scalar(
            select(Order.id)
            .where(
                Order.delivery_person_id == old_dp.id,
                Order.id.notin_([target.id for target in targets]),
                Order.status.notin_(TERMINAL_STATUSES),
            )
            .order_by(Order.created_at.desc())
        )
        old_dp.current_order_id = remaining
    new_dp.current_order_id = targets[0].id

    affected_ids = [str(target.id) for target in targets]
    await log_action(
        db,
        actor_id,
        "order.reassign_courier",
        "order",
        str(order.id),
        {
            "old_courier_id": str(old_courier_id),
            "old_courier_name": old_user.name if old_user else None,
            "new_courier_id": str(new_dp.id),
            "new_courier_name": new_user.name,
            "order_ids": affected_ids,
            "group_id": (
                str(order.parent_order_id) if order.parent_order_id else None
            ),
        },
    )
    await db.commit()

    primary = targets[0]
    await db.refresh(primary)
    schedule_courier_reassigned(
        str(primary.id), str(old_courier_id), str(new_dp.id)
    )
    return primary, affected_ids
