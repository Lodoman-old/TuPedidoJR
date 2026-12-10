"""Chat interno para envíos, mandados, reservaciones y solicitudes."""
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
from app.models.mandado import Mandado
from app.models.reservation import Reservation
from app.models.restaurant import Restaurant
from app.models.service_chat_message import ServiceChatMessage
from app.models.shipment import Shipment
from app.models.store_request import StoreRequest
from app.models.user import User
from app.services.push_service import schedule_service_chat
from app.services.restaurant_access import ORDER_ROLES, have_role, my_restaurants

router = APIRouter()

CONTEXT_TYPES = {"shipment", "mandado", "reservation", "store_request"}
MAX_MESSAGES = 200
CONTEXT_LABELS = {
    "shipment": "Envío",
    "mandado": "Mandado",
    "reservation": "Reservación",
    "store_request": "Solicitud",
}


class ServiceChatSendIn(BaseModel):
    body: str | None = Field(default=None, max_length=1000)
    attachment_url: str | None = Field(default=None, max_length=500)


class ServiceChatMessageOut(BaseModel):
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


class ServiceChatThreadOut(BaseModel):
    context_type: str
    context_id: uuid.UUID
    other_label: str
    unread: int
    has_more: bool = False
    messages: list[ServiceChatMessageOut]


class ServiceChatUnreadThreadOut(BaseModel):
    kind: str = "service"
    context_type: str
    context_id: uuid.UUID
    context_code: str
    label: str
    other_label: str
    unread: int
    last_message: str
    last_at: datetime


class ServiceChatUnreadOut(BaseModel):
    total: int
    threads: list[ServiceChatUnreadThreadOut]


class ServiceChatAdminMessageOut(BaseModel):
    id: uuid.UUID
    context_type: str
    context_id: uuid.UUID
    context_code: str
    restaurant_name: str | None
    sender_role: str
    sender_name: str | None
    body: str
    attachment_url: str | None
    deleted: bool
    created_at: datetime
    deleted_at: datetime | None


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


def _serialize(
    message: ServiceChatMessage, user_id, reported_ids: set | None = None
) -> ServiceChatMessageOut:
    deleted = message.deleted_at is not None
    return ServiceChatMessageOut(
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


async def _courier_user_id(db: AsyncSession, dp_id) -> uuid.UUID | None:
    if not dp_id:
        return None
    courier = await db.get(DeliveryPerson, dp_id)
    return courier.user_id if courier else None


async def _context(
    db: AsyncSession,
    context_type: str,
    context_id: str,
    user: User,
) -> dict:
    if context_type not in CONTEXT_TYPES:
        raise HTTPException(status_code=400, detail="Tipo de chat no válido")
    try:
        context_uuid = uuid.UUID(context_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Registro no encontrado") from None

    if context_type == "shipment":
        item = await db.get(Shipment, context_uuid)
        if not item:
            raise HTTPException(status_code=404, detail="Envío no encontrado")
        restaurant_id = item.store_id
        client_user_id = None
        courier_user_id = await _courier_user_id(db, item.delivery_person_id)
    elif context_type == "mandado":
        item = await db.get(Mandado, context_uuid)
        if not item:
            raise HTTPException(status_code=404, detail="Mandado no encontrado")
        restaurant_id = None
        client_user_id = item.user_id
        courier_user_id = await _courier_user_id(db, item.delivery_person_id)
    elif context_type == "reservation":
        item = await db.get(Reservation, context_uuid)
        if not item:
            raise HTTPException(status_code=404, detail="Reservación no encontrada")
        restaurant_id = item.restaurant_id
        client_user_id = item.user_id
        courier_user_id = None
    else:
        item = await db.get(StoreRequest, context_uuid)
        if not item:
            raise HTTPException(status_code=404, detail="Solicitud no encontrada")
        restaurant_id = item.store_id
        client_user_id = item.user_id
        courier_user_id = None

    if client_user_id and user.id == client_user_id:
        role = "customer"
    elif restaurant_id and await have_role(db, restaurant_id, user, ORDER_ROLES):
        role = "business"
    elif courier_user_id and user.id == courier_user_id:
        role = "courier"
    else:
        raise HTTPException(status_code=403, detail="No puedes acceder a este chat")
    return {
        "item": item,
        "restaurant_id": restaurant_id,
        "client_user_id": client_user_id,
        "courier_user_id": courier_user_id,
        "role": role,
    }


async def _other_label(db: AsyncSession, context: dict) -> str:
    role = context["role"]
    context_type = context["item"].__class__.__name__
    if role == "customer":
        if context["restaurant_id"]:
            name = await db.scalar(
                select(Restaurant.name).where(
                    Restaurant.id == context["restaurant_id"]
                )
            )
            return name or "Negocio"
        return "Repartidor"
    if role == "courier":
        if context["restaurant_id"]:
            return "Negocio"
        return "Cliente"
    if context_type == "Shipment" and context["courier_user_id"]:
        courier = await db.get(User, context["courier_user_id"])
        name = str(courier.name or "").strip() if courier else ""
        return name.split()[0] if name else "Repartidor"
    return "Cliente"


@router.get(
    "/thread/{context_type}/{context_id}",
    response_model=ServiceChatThreadOut,
)
async def get_service_thread(
    context_type: str,
    context_id: str,
    before: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=10, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    context = await _context(db, context_type, context_id, current_user)
    item = context["item"]
    stmt = select(ServiceChatMessage).where(
        ServiceChatMessage.context_type == context_type,
        ServiceChatMessage.context_id == item.id,
    )
    if before:
        stmt = stmt.where(ServiceChatMessage.created_at < before)
    rows = list(
        (
            await db.execute(
                stmt.order_by(ServiceChatMessage.created_at.desc()).limit(limit + 1)
            )
        ).scalars().all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    role = context["role"]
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
            update(ServiceChatMessage)
            .where(
                ServiceChatMessage.context_type == context_type,
                ServiceChatMessage.context_id == item.id,
                ServiceChatMessage.sender_role != role,
                ServiceChatMessage.read_at.is_(None),
                ServiceChatMessage.deleted_at.is_(None),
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
    return ServiceChatThreadOut(
        context_type=context_type,
        context_id=item.id,
        other_label=await _other_label(db, context),
        unread=unread,
        has_more=has_more,
        messages=[
            _serialize(row, current_user.id, reported_ids) for row in rows
        ],
    )


@router.post(
    "/thread/{context_type}/{context_id}",
    response_model=ServiceChatMessageOut,
    status_code=201,
)
async def send_service_message(
    context_type: str,
    context_id: str,
    body: ServiceChatSendIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    context = await _context(db, context_type, context_id, current_user)
    item = context["item"]
    text = (body.body or "").strip()
    attachment_url = _clean_attachment(body.attachment_url)
    if not text and not attachment_url:
        raise HTTPException(status_code=400, detail="Escribe un mensaje o adjunta una foto")
    message = ServiceChatMessage(
        context_type=context_type,
        context_id=item.id,
        restaurant_id=context["restaurant_id"],
        client_user_id=context["client_user_id"],
        courier_user_id=context["courier_user_id"],
        sender_user_id=current_user.id,
        sender_role=context["role"],
        body=text,
        attachment_url=attachment_url,
        attachment_type=_attachment_type(attachment_url),
    )
    db.add(message)
    await db.commit()
    await db.refresh(message)
    schedule_service_chat(str(message.id))
    return _serialize(message, current_user.id)


@router.get("/unread", response_model=ServiceChatUnreadOut)
async def service_unread(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    contexts: dict[tuple[str, str], dict] = {}

    mandados = (
        await db.execute(select(Mandado).where(Mandado.user_id == current_user.id))
    ).scalars().all()
    for item in mandados:
        contexts[("mandado", str(item.id))] = {
            "context_type": "mandado",
            "context_id": item.id,
            "restaurant_id": None,
            "client_user_id": item.user_id,
            "courier_user_id": await _courier_user_id(db, item.delivery_person_id),
            "role": "customer",
        }
    reservations = (
        await db.execute(
            select(Reservation).where(Reservation.user_id == current_user.id)
        )
    ).scalars().all()
    for item in reservations:
        contexts[("reservation", str(item.id))] = {
            "context_type": "reservation",
            "context_id": item.id,
            "restaurant_id": item.restaurant_id,
            "client_user_id": item.user_id,
            "courier_user_id": None,
            "role": "customer",
        }
    requests = (
        await db.execute(
            select(StoreRequest).where(StoreRequest.user_id == current_user.id)
        )
    ).scalars().all()
    for item in requests:
        contexts[("store_request", str(item.id))] = {
            "context_type": "store_request",
            "context_id": item.id,
            "restaurant_id": item.store_id,
            "client_user_id": item.user_id,
            "courier_user_id": None,
            "role": "customer",
        }

    owned = await my_restaurants(db, current_user)
    business_ids = [
        restaurant.id
        for restaurant in owned
        if await have_role(db, restaurant.id, current_user, ORDER_ROLES)
    ]
    if business_ids:
        for item in (
            await db.execute(
                select(Shipment).where(Shipment.store_id.in_(business_ids))
            )
        ).scalars().all():
            contexts[("shipment", str(item.id))] = {
                "context_type": "shipment",
                "context_id": item.id,
                "restaurant_id": item.store_id,
                "client_user_id": None,
                "courier_user_id": await _courier_user_id(db, item.delivery_person_id),
                "role": "business",
            }
        for item in (
            await db.execute(
                select(Reservation).where(Reservation.restaurant_id.in_(business_ids))
            )
        ).scalars().all():
            contexts[("reservation", str(item.id))] = {
                "context_type": "reservation",
                "context_id": item.id,
                "restaurant_id": item.restaurant_id,
                "client_user_id": item.user_id,
                "courier_user_id": None,
                "role": "business",
            }
        for item in (
            await db.execute(
                select(StoreRequest).where(StoreRequest.store_id.in_(business_ids))
            )
        ).scalars().all():
            contexts[("store_request", str(item.id))] = {
                "context_type": "store_request",
                "context_id": item.id,
                "restaurant_id": item.store_id,
                "client_user_id": item.user_id,
                "courier_user_id": None,
                "role": "business",
            }

    courier = await db.scalar(
        select(DeliveryPerson).where(DeliveryPerson.user_id == current_user.id)
    )
    if courier:
        for item in (
            await db.execute(
                select(Shipment).where(Shipment.delivery_person_id == courier.id)
            )
        ).scalars().all():
            contexts[("shipment", str(item.id))] = {
                "context_type": "shipment",
                "context_id": item.id,
                "restaurant_id": item.store_id,
                "client_user_id": None,
                "courier_user_id": courier.user_id,
                "role": "courier",
            }
        for item in (
            await db.execute(
                select(Mandado).where(Mandado.delivery_person_id == courier.id)
            )
        ).scalars().all():
            contexts[("mandado", str(item.id))] = {
                "context_type": "mandado",
                "context_id": item.id,
                "restaurant_id": None,
                "client_user_id": item.user_id,
                "courier_user_id": courier.user_id,
                "role": "courier",
            }

    if not contexts:
        return ServiceChatUnreadOut(total=0, threads=[])

    context_ids = [data["context_id"] for data in contexts.values()]
    messages = list(
        (
            await db.execute(
                select(ServiceChatMessage).where(
                    ServiceChatMessage.context_id.in_(context_ids),
                    ServiceChatMessage.read_at.is_(None),
                    ServiceChatMessage.deleted_at.is_(None),
                )
            )
        ).scalars().all()
    )
    restaurant_ids = {
        data["restaurant_id"] for data in contexts.values() if data["restaurant_id"]
    }
    restaurant_names = {
        str(row.id): row.name
        for row in (
            await db.execute(
                select(Restaurant.id, Restaurant.name).where(
                    Restaurant.id.in_(restaurant_ids)
                )
            )
        ).all()
    }

    grouped: dict[tuple[str, str], dict] = {}
    for message in messages:
        key = (message.context_type, str(message.context_id))
        data = contexts.get(key)
        if not data or message.sender_role == data["role"]:
            continue
        entry = grouped.setdefault(
            key,
            {
                **data,
                "unread": 0,
                "last_message": "",
                "last_at": message.created_at,
            },
        )
        entry["unread"] += 1
        if message.created_at >= entry["last_at"]:
            entry["last_at"] = message.created_at
            entry["last_message"] = message.body or (
                "Foto" if message.attachment_url else "Mensaje"
            )

    threads = []
    for entry in grouped.values():
        restaurant_name = restaurant_names.get(
            str(entry["restaurant_id"]), "Negocio"
        )
        if entry["context_type"] == "mandado":
            other_label = "Repartidor" if entry["role"] == "customer" else "Cliente"
        elif entry["context_type"] == "shipment":
            other_label = "Negocio" if entry["role"] == "courier" else "Repartidor"
        else:
            other_label = "Cliente" if entry["role"] == "business" else restaurant_name
        threads.append(
            ServiceChatUnreadThreadOut(
                context_type=entry["context_type"],
                context_id=entry["context_id"],
                context_code=str(entry["context_id"])[:8],
                label=f"{CONTEXT_LABELS.get(entry['context_type'], 'Servicio')} #{str(entry['context_id'])[:8]}",
                other_label=other_label,
                unread=entry["unread"],
                last_message=entry["last_message"][:200],
                last_at=entry["last_at"],
            )
        )
    threads.sort(key=lambda row: row.last_at, reverse=True)
    return ServiceChatUnreadOut(
        total=sum(row.unread for row in threads),
        threads=threads,
    )


@router.get(
    "/admin/messages",
    response_model=list[ServiceChatAdminMessageOut],
)
async def admin_service_messages(
    q: str | None = Query(default=None, max_length=100),
    deleted: bool = Query(default=False),
    include_deleted: bool = Query(default=False),
    context_type: str | None = Query(default=None),
    context_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=300),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    stmt = (
        select(ServiceChatMessage, User.name, Restaurant.name)
        .outerjoin(User, User.id == ServiceChatMessage.sender_user_id)
        .outerjoin(Restaurant, Restaurant.id == ServiceChatMessage.restaurant_id)
        .order_by(ServiceChatMessage.created_at.asc())
        .limit(limit)
    )
    if include_deleted:
        pass
    elif deleted:
        stmt = stmt.where(ServiceChatMessage.deleted_at.is_not(None))
    else:
        stmt = stmt.where(ServiceChatMessage.deleted_at.is_(None))
    if context_type:
        if context_type not in CONTEXT_TYPES:
            raise HTTPException(status_code=400, detail="Tipo de chat no válido")
        stmt = stmt.where(ServiceChatMessage.context_type == context_type)
    if context_id:
        try:
            context_uuid = uuid.UUID(context_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Registro inválido") from None
        stmt = stmt.where(ServiceChatMessage.context_id == context_uuid)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                ServiceChatMessage.body.ilike(like),
                cast(ServiceChatMessage.context_id, String).ilike(like),
                Restaurant.name.ilike(like),
            )
        )
    rows = (await db.execute(stmt)).all()
    return [
        ServiceChatAdminMessageOut(
            id=message.id,
            context_type=message.context_type,
            context_id=message.context_id,
            context_code=str(message.context_id)[:8],
            restaurant_name=restaurant_name,
            sender_role=message.sender_role,
            sender_name=sender_name,
            body=message.body,
            attachment_url=message.attachment_url,
            deleted=message.deleted_at is not None,
            created_at=message.created_at,
            deleted_at=message.deleted_at,
        )
        for message, sender_name, restaurant_name in rows
    ]


@router.delete("/admin/messages/{message_id}")
async def admin_delete_service_message(
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    try:
        message_uuid = uuid.UUID(message_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado") from None
    message = await db.get(ServiceChatMessage, message_uuid)
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    message.deleted_at = datetime.now(timezone.utc)
    message.deleted_by = current_user.id
    await db.commit()
    return {"ok": True}


@router.post("/admin/messages/{message_id}/restore")
async def admin_restore_service_message(
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    try:
        message_uuid = uuid.UUID(message_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado") from None
    message = await db.get(ServiceChatMessage, message_uuid)
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    message.deleted_at = None
    message.deleted_by = None
    await db.commit()
    return {"ok": True}
