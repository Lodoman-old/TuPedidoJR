"""Chat interno por pedido.

Canales:
* ``business``: cliente ↔ negocio.
* ``courier``: cliente ↔ repartidor.

Nunca se exponen teléfonos ni se abren enlaces externos. Cada mensaje queda
guardado en la plataforma y solo lo ven las partes del pedido.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.order_chat_message import OrderChatMessage
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.restaurant_access import ORDER_ROLES, have_role

router = APIRouter()

CHANNELS = {"business", "courier"}
MAX_MESSAGES = 200


class ChatSendIn(BaseModel):
    body: str = Field(min_length=1, max_length=1000)


class ChatMessageOut(BaseModel):
    id: uuid.UUID
    sender_role: str
    body: str
    mine: bool
    created_at: datetime


class ChatThreadOut(BaseModel):
    channel: str
    other_label: str
    unread: int
    messages: list[ChatMessageOut]


def _short_name(value: str | None) -> str:
    parts = str(value or "").strip().split()
    if not parts:
        return "Repartidor"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


async def _access(
    db: AsyncSession,
    order_id: str,
    channel: str,
    user: User,
) -> tuple[Order, str]:
    if channel not in CHANNELS:
        raise HTTPException(status_code=400, detail="Canal de chat no válido")
    try:
        order_uuid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Pedido no encontrado") from None
    order = await db.get(Order, order_uuid)
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    if order.user_id == user.id:
        return order, "customer"
    if channel == "business" and await have_role(
        db, order.restaurant_id, user, ORDER_ROLES
    ):
        return order, "business"
    if channel == "courier":
        courier = await db.scalar(
            select(DeliveryPerson).where(DeliveryPerson.user_id == user.id)
        )
        if courier and order.delivery_person_id == courier.id:
            return order, "courier"
    raise HTTPException(status_code=403, detail="No puedes acceder a este chat")


async def _other_label(
    db: AsyncSession,
    order: Order,
    channel: str,
    role: str,
) -> str:
    if role != "customer":
        return "Cliente"
    if channel == "business":
        name = await db.scalar(
            select(Restaurant.name).where(Restaurant.id == order.restaurant_id)
        )
        return name or "Negocio"
    if not order.delivery_person_id:
        return "Repartidor"
    courier = await db.get(DeliveryPerson, order.delivery_person_id)
    courier_user = await db.get(User, courier.user_id) if courier else None
    return _short_name(courier_user.name if courier_user else None)


def _serialize(
    message: OrderChatMessage, role: str, user_id
) -> ChatMessageOut:
    return ChatMessageOut(
        id=message.id,
        sender_role=message.sender_role,
        body=message.body,
        mine=message.sender_user_id == user_id,
        created_at=message.created_at,
    )


@router.get("/orders/{order_id}/{channel}", response_model=ChatThreadOut)
async def get_thread(
    order_id: str,
    channel: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order, role = await _access(db, order_id, channel, current_user)
    rows = list(
        (
            await db.execute(
                select(OrderChatMessage)
                .where(
                    OrderChatMessage.order_id == order.id,
                    OrderChatMessage.channel == channel,
                )
                .order_by(OrderChatMessage.created_at.desc())
                .limit(MAX_MESSAGES)
            )
        ).scalars().all()
    )
    rows.reverse()
    unread = sum(
        1
        for row in rows
        if row.sender_role != role and row.read_at is None
    )
    if unread:
        await db.execute(
            update(OrderChatMessage)
            .where(
                OrderChatMessage.order_id == order.id,
                OrderChatMessage.channel == channel,
                OrderChatMessage.sender_role != role,
                OrderChatMessage.read_at.is_(None),
            )
            .values(read_at=datetime.now(timezone.utc))
        )
        await db.commit()
    return ChatThreadOut(
        channel=channel,
        other_label=await _other_label(db, order, channel, role),
        unread=unread,
        messages=[
            _serialize(row, role, current_user.id) for row in rows
        ],
    )


@router.post(
    "/orders/{order_id}/{channel}",
    response_model=ChatMessageOut,
    status_code=201,
)
async def send_message(
    order_id: str,
    channel: str,
    body: ChatSendIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order, role = await _access(db, order_id, channel, current_user)
    text = body.body.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Escribe un mensaje")
    message = OrderChatMessage(
        order_id=order.id,
        channel=channel,
        sender_user_id=current_user.id,
        sender_role=role,
        body=text,
    )
    db.add(message)
    await db.commit()
    await db.refresh(message)
    return _serialize(message, role, current_user.id)
