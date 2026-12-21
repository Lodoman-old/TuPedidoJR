"""Asignación de uno o varios pedidos a un repartidor."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.user import User
from app.services.audit_service import log_action
from app.services.courier_limits import active_service_count, service_limits
from app.services.push_service import schedule_courier_assigned, schedule_new_order

TERMINAL_STATUSES = ("delivered", "cancelled", "delivery_failed")


async def assign_orders_to_courier(
    db: AsyncSession,
    courier: DeliveryPerson,
    order_ids: list,
    *,
    actor_id=None,
    audit_action: str = "order.assign_group",
    validate_courier: bool = True,
) -> list[Order]:
    """Valida con bloqueo de fila y asigna varios pedidos al repartidor.

    El monitor puede mostrar una sugerencia desactualizada: el repartidor pudo
    aceptar uno de esos pedidos segundos antes. Por eso aquí se bloquea la fila
    del repartidor y las filas de los pedidos, se releen y solo se asigna si
    todos siguen libres. Si cualquiera cambió, no se asigna ninguno.
    """
    locked_courier = await db.scalar(
        select(DeliveryPerson)
        .where(DeliveryPerson.id == courier.id)
        .with_for_update()
    )
    if not locked_courier:
        raise HTTPException(status_code=404, detail="Repartidor no encontrado")
    courier = locked_courier

    if validate_courier:
        user = await db.get(User, courier.user_id)
        if not user or not user.is_active or not courier.is_available:
            raise HTTPException(status_code=400, detail="El repartidor no está disponible")

    normalized = []
    for order_id in order_ids:
        try:
            normalized.append(uuid.UUID(str(order_id)))
        except ValueError:
            raise HTTPException(status_code=400, detail="Pedido con identificador inválido") from None
    unique_ids = sorted(set(normalized), key=str)

    rows = (
        await db.execute(
            select(Order)
            .where(Order.id.in_(unique_ids))
            .order_by(Order.id)
            .with_for_update()
        )
    ).scalars().all()
    by_id = {str(order.id): order for order in rows}
    if len(by_id) != len(unique_ids):
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    orders: list[Order] = []
    for order_uuid in unique_ids:
        order = by_id[str(order_uuid)]
        if order.status in TERMINAL_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"El pedido #{str(order.id)[:8]} ya está cerrado",
            )
        if order.delivery_person_id:
            raise HTTPException(
                status_code=400,
                detail=f"El pedido #{str(order.id)[:8]} ya fue tomado por otro repartidor",
            )
        if order.delivery_mode != "platform" or order.admin_delivery:
            raise HTTPException(
                status_code=400,
                detail=f"El pedido #{str(order.id)[:8]} no se entrega con TuPedidoJR",
            )
        orders.append(order)

    parent_ids = {order.parent_order_id for order in orders if order.parent_order_id}
    for parent_id in parent_ids:
        active_children = set(
            (
                await db.execute(
                    select(Order.id).where(
                        Order.parent_order_id == parent_id,
                        Order.status.notin_(TERMINAL_STATUSES),
                    )
                )
            ).scalars().all()
        )
        selected_children = {
            order.id for order in orders if order.parent_order_id == parent_id
        }
        if selected_children != active_children:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Debes asignar todos los negocios del pedido múltiple al "
                    "mismo repartidor."
                ),
            )

    service_units = len({
        ("group", str(order.parent_order_id))
        if order.parent_order_id
        else ("order", str(order.id))
        for order in orders
    })
    max_services, _warn = await service_limits(db)
    active = await active_service_count(db, courier.id)
    if active + service_units > max_services:
        raise HTTPException(
            status_code=400,
            detail=(
                f"El repartidor ya tiene {active} servicios activos y el límite es "
                f"{max_services}. No caben {service_units} servicios en el grupo."
            ),
        )

    now = datetime.now(timezone.utc)
    for order in orders:
        order.delivery_person_id = courier.id
        if order.status in ("pending", "awaiting_courier"):
            order.status = "preparing"
            if order.confirmed_at is None:
                order.confirmed_at = now
        order.no_courier_hold = False
        order.no_courier_decision_deadline = None
        order.courier_approval_deadline = None
        order.near_closing = False
        order.business_confirmation_deadline = None

    action = audit_action if actor_id else "order.assign_group_auto"
    await log_action(
        db,
        actor_id,
        action,
        "order",
        orders[0].id if len(orders) == 1 else None,
        {
            "courier_id": str(courier.id),
            "order_ids": [str(order.id) for order in orders],
            "automatic": actor_id is None,
        },
    )
    await db.commit()
    for order in orders:
        schedule_courier_assigned(str(order.id))
        schedule_new_order(str(order.id))
    return orders
