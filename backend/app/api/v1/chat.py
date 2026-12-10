"""Chat interno por pedido.

Canales:
* ``business``: cliente ↔ negocio.
* ``courier``: cliente ↔ repartidor.

Nunca se exponen teléfonos ni se abren enlaces externos. Cada mensaje queda
guardado en la plataforma, admite una foto y solo lo ven las partes del pedido.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_superuser
from app.db.session import get_db
from app.models.delivery_person import DeliveryPerson
from app.models.chat_flags import ChatReport
from app.models.order import Order
from app.models.order_chat_message import OrderChatMessage
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.push_service import schedule_chat_message
from app.services.restaurant_access import (
    ORDER_ROLES,
    have_role,
    my_restaurants,
)

router = APIRouter()

CHANNELS = {"business", "courier", "business_courier"}
MAX_MESSAGES = 200
CHANNEL_FOR_ROLE = {
    "customer": {"business", "courier"},
    "business": {"business", "business_courier"},
    "courier": {"courier", "business_courier"},
}
ROLE_LABELS = {
    "customer": "Cliente",
    "business": "Negocio",
    "courier": "Repartidor",
}


class ChatSendIn(BaseModel):
    body: str | None = Field(default=None, max_length=1000)
    attachment_url: str | None = Field(default=None, max_length=500)


class ChatMessageOut(BaseModel):
    id: uuid.UUID
    sender_role: str
    body: str
    attachment_url: str | None = None
    attachment_type: str | None = None
    mine: bool
    deleted: bool = False
    read: bool = False
    delivered: bool = False
    reported: bool = False
    created_at: datetime


class ChatThreadOut(BaseModel):
    channel: str
    other_label: str
    unread: int
    has_more: bool = False
    messages: list[ChatMessageOut]


class ChatUnreadThreadOut(BaseModel):
    order_id: uuid.UUID
    order_code: str
    channel: str
    other_label: str
    unread: int
    last_message: str
    last_at: datetime


class ChatUnreadOut(BaseModel):
    total: int
    threads: list[ChatUnreadThreadOut]


class ChatAdminMessageOut(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    order_code: str
    channel: str
    sender_role: str
    sender_name: str | None
    body: str
    attachment_url: str | None
    deleted: bool
    created_at: datetime
    deleted_at: datetime | None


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

    if order.user_id == user.id and channel in ("business", "courier"):
        return order, "customer"

    restaurant_role = await have_role(
        db, order.restaurant_id, user, ORDER_ROLES
    )
    if channel == "business" and restaurant_role:
        return order, "business"

    courier = None
    if channel in ("courier", "business_courier"):
        courier = await db.scalar(
            select(DeliveryPerson).where(DeliveryPerson.user_id == user.id)
        )
        if courier and order.delivery_person_id == courier.id:
            return order, "courier"

    if channel == "business_courier" and restaurant_role:
        return order, "business"

    raise HTTPException(status_code=403, detail="No puedes acceder a este chat")


async def _other_label(
    db: AsyncSession,
    order: Order,
    channel: str,
    role: str,
) -> str:
    if channel == "business_courier":
        if role == "business":
            if not order.delivery_person_id:
                return "Repartidor"
            courier = await db.get(DeliveryPerson, order.delivery_person_id)
            courier_user = await db.get(User, courier.user_id) if courier else None
            return _short_name(courier_user.name if courier_user else None)
        name = await db.scalar(
            select(Restaurant.name).where(Restaurant.id == order.restaurant_id)
        )
        return name or "Negocio"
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
    message: OrderChatMessage, role: str, user_id, reported_ids: set | None = None
) -> ChatMessageOut:
    deleted = message.deleted_at is not None
    return ChatMessageOut(
        id=message.id,
        sender_role=message.sender_role,
        body="" if deleted else message.body,
        attachment_url=None if deleted else message.attachment_url,
        attachment_type=None if deleted else message.attachment_type,
        mine=message.sender_user_id == user_id,
        deleted=deleted,
        read=message.read_at is not None,
        delivered=message.delivered_at is not None or message.read_at is not None,
        reported=bool(reported_ids and message.id in reported_ids),
        created_at=message.created_at,
    )


def _clean_attachment(value: str | None) -> str | None:
    if not value:
        return None
    url = value.strip()
    if not url or len(url) > 500:
        raise HTTPException(status_code=400, detail="Foto no válida")
    if not url.startswith(("/static/", "http://", "https://")):
        raise HTTPException(status_code=400, detail="Foto no válida")
    return url


def _attachment_type(url: str | None) -> str | None:
    if not url:
        return None
    lowered = url.lower().split("?", 1)[0]
    if lowered.endswith((".webp", ".jpg", ".jpeg", ".png", ".gif")):
        return "image"
    if lowered.endswith((".mp3", ".m4a", ".aac", ".ogg", ".wav", ".webm")):
        return "audio"
    if lowered.endswith(".pdf"):
        return "pdf"
    if "maps.google" in lowered or "google.com/maps" in lowered:
        return "location"
    return "file"


async def _accessible_roles(
    db: AsyncSession,
    user: User,
) -> dict[str, str]:
    """Órdenes visibles para el usuario y el rol con el que participa."""
    if user.is_superuser:
        return {}
    roles: dict[str, str] = {}
    customer_ids = (
        await db.execute(select(Order.id).where(Order.user_id == user.id))
    ).scalars().all()
    for order_id in customer_ids:
        roles[str(order_id)] = "customer"

    owned = await my_restaurants(db, user)
    business_ids = [
        restaurant.id
        for restaurant in owned
        if await have_role(db, restaurant.id, user, ORDER_ROLES)
    ]
    if business_ids:
        order_ids = (
            await db.execute(
                select(Order.id).where(Order.restaurant_id.in_(business_ids))
            )
        ).scalars().all()
        for order_id in order_ids:
            roles.setdefault(str(order_id), "business")

    courier = await db.scalar(
        select(DeliveryPerson).where(DeliveryPerson.user_id == user.id)
    )
    if courier:
        order_ids = (
            await db.execute(
                select(Order.id).where(Order.delivery_person_id == courier.id)
            )
        ).scalars().all()
        for order_id in order_ids:
            roles.setdefault(str(order_id), "courier")
    return roles


@router.get("/orders/{order_id}/{channel}", response_model=ChatThreadOut)
async def get_thread(
    order_id: str,
    channel: str,
    before: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=10, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    order, role = await _access(db, order_id, channel, current_user)
    stmt = select(OrderChatMessage).where(
        OrderChatMessage.order_id == order.id,
        OrderChatMessage.channel == channel,
    )
    if before:
        stmt = stmt.where(OrderChatMessage.created_at < before)
    rows = list(
        (
            await db.execute(
                stmt.order_by(OrderChatMessage.created_at.desc()).limit(limit + 1)
            )
        ).scalars().all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    unread = sum(
        1
        for row in rows
        if row.sender_role != role
        and row.read_at is None
        and row.deleted_at is None
    )
    if any(
        row.sender_role != role
        and row.read_at is None
        and row.deleted_at is None
        for row in rows
    ):
        now = datetime.now(timezone.utc)
        await db.execute(
            update(OrderChatMessage)
            .where(
                OrderChatMessage.order_id == order.id,
                OrderChatMessage.channel == channel,
                OrderChatMessage.sender_role != role,
                OrderChatMessage.read_at.is_(None),
                OrderChatMessage.deleted_at.is_(None),
            )
            .values(read_at=now, delivered_at=now)
        )
        await db.commit()
    reported_ids: set = set()
    if rows:
        reported_ids = set(
            (
                await db.execute(
                    select(ChatReport.message_id).where(
                        ChatReport.reporter_user_id == current_user.id,
                        ChatReport.message_id.in_([row.id for row in rows]),
                    )
                )
            ).scalars().all()
        )
    return ChatThreadOut(
        channel=channel,
        other_label=await _other_label(db, order, channel, role),
        unread=unread,
        has_more=has_more,
        messages=[
            _serialize(row, role, current_user.id, reported_ids) for row in rows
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
    text = (body.body or "").strip()
    attachment_url = _clean_attachment(body.attachment_url)
    if not text and not attachment_url:
        raise HTTPException(status_code=400, detail="Escribe un mensaje o adjunta una foto")
    message = OrderChatMessage(
        order_id=order.id,
        channel=channel,
        sender_user_id=current_user.id,
        sender_role=role,
        body=text,
        attachment_url=attachment_url,
        attachment_type=_attachment_type(attachment_url),
    )
    db.add(message)
    await db.commit()
    await db.refresh(message)
    schedule_chat_message(str(message.id))
    return _serialize(message, role, current_user.id)


@router.get("/unread", response_model=ChatUnreadOut)
async def unread_summary(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    roles = await _accessible_roles(db, current_user)
    if not roles:
        return ChatUnreadOut(total=0, threads=[])
    order_ids = [uuid.UUID(order_id) for order_id in roles]
    rows = list(
        (
            await db.execute(
                select(OrderChatMessage).where(
                    OrderChatMessage.order_id.in_(order_ids),
                    OrderChatMessage.read_at.is_(None),
                    OrderChatMessage.deleted_at.is_(None),
                )
            )
        ).scalars().all()
    )
    grouped: dict[tuple[str, str], dict] = {}
    for row in rows:
        role = roles.get(str(row.order_id))
        if not role or row.sender_role == role:
            continue
        if row.channel not in CHANNEL_FOR_ROLE[role]:
            continue
        key = (str(row.order_id), row.channel)
        entry = grouped.setdefault(
            key,
            {
                "order_id": row.order_id,
                "channel": row.channel,
                "unread": 0,
                "last_message": "",
                "last_at": row.created_at,
            },
        )
        entry["unread"] += 1
        if row.created_at >= entry["last_at"]:
            entry["last_at"] = row.created_at
            entry["last_message"] = row.body or ("Foto" if row.attachment_url else "Mensaje")

    orders = {
        str(order.id): order
        for order in (
            await db.execute(select(Order).where(Order.id.in_(order_ids)))
        ).scalars().all()
    }
    threads = []
    for entry in grouped.values():
        order = orders.get(str(entry["order_id"]))
        if not order:
            continue
        role = roles[str(entry["order_id"])]
        threads.append(
            ChatUnreadThreadOut(
                order_id=entry["order_id"],
                order_code=str(entry["order_id"])[:8],
                channel=entry["channel"],
                other_label=await _other_label(
                    db, order, entry["channel"], role
                ),
                unread=entry["unread"],
                last_message=entry["last_message"][:200],
                last_at=entry["last_at"],
            )
        )
    threads.sort(key=lambda row: row.last_at, reverse=True)
    return ChatUnreadOut(
        total=sum(row.unread for row in threads),
        threads=threads,
    )


@router.get("/admin/messages", response_model=list[ChatAdminMessageOut])
async def admin_messages(
    q: str | None = Query(default=None, max_length=100),
    deleted: bool = Query(default=False),
    include_deleted: bool = Query(default=False),
    order_id: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=300),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    stmt = (
        select(OrderChatMessage, User.name)
        .outerjoin(User, User.id == OrderChatMessage.sender_user_id)
        .order_by(OrderChatMessage.created_at.asc())
        .limit(limit)
    )
    if include_deleted:
        pass
    elif deleted:
        stmt = stmt.where(OrderChatMessage.deleted_at.is_not(None))
    else:
        stmt = stmt.where(OrderChatMessage.deleted_at.is_(None))
    if order_id:
        try:
            order_uuid = uuid.UUID(order_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Pedido inválido") from None
        stmt = stmt.where(OrderChatMessage.order_id == order_uuid)
    if channel:
        stmt = stmt.where(OrderChatMessage.channel == channel)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                OrderChatMessage.body.ilike(like),
                cast(OrderChatMessage.order_id, String).ilike(like),
            )
        )
    rows = (await db.execute(stmt)).all()
    return [
        ChatAdminMessageOut(
            id=message.id,
            order_id=message.order_id,
            order_code=str(message.order_id)[:8],
            channel=message.channel,
            sender_role=message.sender_role,
            sender_name=name,
            body=message.body,
            attachment_url=message.attachment_url,
            deleted=message.deleted_at is not None,
            created_at=message.created_at,
            deleted_at=message.deleted_at,
        )
        for message, name in rows
    ]


@router.delete("/admin/messages/{message_id}")
async def admin_delete_message(
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    try:
        message_uuid = uuid.UUID(message_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado") from None
    message = await db.get(OrderChatMessage, message_uuid)
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    message.deleted_at = datetime.now(timezone.utc)
    message.deleted_by = current_user.id
    await db.commit()
    return {"ok": True}


@router.post("/admin/messages/{message_id}/restore")
async def admin_restore_message(
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    try:
        message_uuid = uuid.UUID(message_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado") from None
    message = await db.get(OrderChatMessage, message_uuid)
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    message.deleted_at = None
    message.deleted_by = None
    await db.commit()
    return {"ok": True}
