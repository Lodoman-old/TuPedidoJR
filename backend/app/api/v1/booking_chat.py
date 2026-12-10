"""Chat interno para citas, rentas y alojamiento."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_superuser
from app.db.session import get_db
from app.models.appointment import Appointment
from app.models.booking_chat_message import BookingChatMessage
from app.models.chat_flags import ChatReport
from app.models.rental_booking import RentalBooking
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.push_service import schedule_booking_chat
from app.services.restaurant_access import ORDER_ROLES, have_role, my_restaurants

router = APIRouter()

CONTEXT_TYPES = {"appointment", "rental", "lodging"}
MAX_MESSAGES = 200


class BookingChatSendIn(BaseModel):
    body: str | None = Field(default=None, max_length=1000)
    attachment_url: str | None = Field(default=None, max_length=500)


class BookingChatMessageOut(BaseModel):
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


class BookingChatThreadOut(BaseModel):
    context_type: str
    context_id: uuid.UUID
    other_label: str
    unread: int
    has_more: bool = False
    messages: list[BookingChatMessageOut]


class BookingChatUnreadThreadOut(BaseModel):
    kind: str = "booking"
    context_type: str
    context_id: uuid.UUID
    context_code: str
    label: str
    other_label: str
    unread: int
    last_message: str
    last_at: datetime


class BookingChatUnreadOut(BaseModel):
    total: int
    threads: list[BookingChatUnreadThreadOut]


class BookingChatAdminMessageOut(BaseModel):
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
    message: BookingChatMessage, user_id, reported_ids: set | None = None
) -> BookingChatMessageOut:
    deleted = message.deleted_at is not None
    return BookingChatMessageOut(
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


async def _context(
    db: AsyncSession,
    context_type: str,
    context_id: str,
    user: User,
) -> tuple[str, uuid.UUID, str, object]:
    if context_type not in CONTEXT_TYPES:
        raise HTTPException(status_code=400, detail="Tipo de chat no válido")
    try:
        context_uuid = uuid.UUID(context_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Reserva no encontrada") from None

    if context_type == "appointment":
        item = await db.get(Appointment, context_uuid)
        if not item:
            raise HTTPException(status_code=404, detail="Cita no encontrada")
        restaurant_id = item.restaurant_id
        client_user_id = item.client_user_id
    else:
        item = await db.get(RentalBooking, context_uuid)
        if not item or item.booking_kind != context_type:
            raise HTTPException(status_code=404, detail="Reserva no encontrada")
        restaurant_id = item.restaurant_id
        client_user_id = item.client_user_id

    if client_user_id and user.id == client_user_id:
        role = "customer"
    elif await have_role(db, restaurant_id, user, ORDER_ROLES):
        role = "business"
    else:
        raise HTTPException(status_code=403, detail="No puedes acceder a este chat")
    return context_type, restaurant_id, role, item


async def _other_label(
    db: AsyncSession,
    restaurant_id,
    role: str,
) -> str:
    if role != "customer":
        return "Cliente"
    name = await db.scalar(
        select(Restaurant.name).where(Restaurant.id == restaurant_id)
    )
    return name or "Negocio"


@router.get(
    "/thread/{context_type}/{context_id}",
    response_model=BookingChatThreadOut,
)
async def get_booking_thread(
    context_type: str,
    context_id: str,
    before: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=10, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    context_type, restaurant_id, role, item = await _context(
        db, context_type, context_id, current_user
    )
    stmt = select(BookingChatMessage).where(
        BookingChatMessage.context_type == context_type,
        BookingChatMessage.context_id == item.id,
    )
    if before:
        stmt = stmt.where(BookingChatMessage.created_at < before)
    rows = list(
        (
            await db.execute(
                stmt.order_by(BookingChatMessage.created_at.desc()).limit(limit + 1)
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
            update(BookingChatMessage)
            .where(
                BookingChatMessage.context_type == context_type,
                BookingChatMessage.context_id == item.id,
                BookingChatMessage.sender_role != role,
                BookingChatMessage.read_at.is_(None),
                BookingChatMessage.deleted_at.is_(None),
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
    return BookingChatThreadOut(
        context_type=context_type,
        context_id=item.id,
        other_label=await _other_label(db, restaurant_id, role),
        unread=unread,
        has_more=has_more,
        messages=[
            _serialize(row, current_user.id, reported_ids) for row in rows
        ],
    )


@router.post(
    "/thread/{context_type}/{context_id}",
    response_model=BookingChatMessageOut,
    status_code=201,
)
async def send_booking_message(
    context_type: str,
    context_id: str,
    body: BookingChatSendIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    context_type, _restaurant_id, role, item = await _context(
        db, context_type, context_id, current_user
    )
    text = (body.body or "").strip()
    attachment_url = _clean_attachment(body.attachment_url)
    if not text and not attachment_url:
        raise HTTPException(status_code=400, detail="Escribe un mensaje o adjunta una foto")
    message = BookingChatMessage(
        context_type=context_type,
        context_id=item.id,
        restaurant_id=item.restaurant_id,
        client_user_id=item.client_user_id,
        sender_user_id=current_user.id,
        sender_role=role,
        body=text,
        attachment_url=attachment_url,
        attachment_type=_attachment_type(attachment_url),
    )
    db.add(message)
    await db.commit()
    await db.refresh(message)
    schedule_booking_chat(str(message.id))
    return _serialize(message, current_user.id)


@router.get("/unread", response_model=BookingChatUnreadOut)
async def booking_unread(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    contexts: dict[tuple[str, str], dict] = {}

    appointments = (
        await db.execute(
            select(Appointment).where(Appointment.client_user_id == current_user.id)
        )
    ).scalars().all()
    for item in appointments:
        contexts[("appointment", str(item.id))] = {
            "context_type": "appointment",
            "context_id": item.id,
            "restaurant_id": item.restaurant_id,
            "client_user_id": item.client_user_id,
            "role": "customer",
            "restaurant_name": "",
        }

    bookings = (
        await db.execute(
            select(RentalBooking).where(
                RentalBooking.client_user_id == current_user.id
            )
        )
    ).scalars().all()
    for item in bookings:
        if item.booking_kind not in ("rental", "lodging"):
            continue
        contexts[(item.booking_kind, str(item.id))] = {
            "context_type": item.booking_kind,
            "context_id": item.id,
            "restaurant_id": item.restaurant_id,
            "client_user_id": item.client_user_id,
            "role": "customer",
            "restaurant_name": "",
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
                select(Appointment).where(Appointment.restaurant_id.in_(business_ids))
            )
        ).scalars().all():
            contexts[("appointment", str(item.id))] = {
                "context_type": "appointment",
                "context_id": item.id,
                "restaurant_id": item.restaurant_id,
                "client_user_id": item.client_user_id,
                "role": "business",
                "restaurant_name": "",
            }
        for item in (
            await db.execute(
                select(RentalBooking).where(
                    RentalBooking.restaurant_id.in_(business_ids)
                )
            )
        ).scalars().all():
            if item.booking_kind not in ("rental", "lodging"):
                continue
            contexts[(item.booking_kind, str(item.id))] = {
                "context_type": item.booking_kind,
                "context_id": item.id,
                "restaurant_id": item.restaurant_id,
                "client_user_id": item.client_user_id,
                "role": "business",
                "restaurant_name": "",
            }

    if not contexts:
        return BookingChatUnreadOut(total=0, threads=[])

    context_ids = [data["context_id"] for data in contexts.values()]
    rows = list(
        (
            await db.execute(
                select(BookingChatMessage).where(
                    BookingChatMessage.context_id.in_(context_ids),
                    BookingChatMessage.read_at.is_(None),
                    BookingChatMessage.deleted_at.is_(None),
                )
            )
        ).scalars().all()
    )

    restaurant_ids = {data["restaurant_id"] for data in contexts.values()}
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
    for message in rows:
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

    labels = {
        "appointment": "Cita",
        "rental": "Renta",
        "lodging": "Alojamiento",
    }
    threads = []
    for entry in grouped.values():
        name = restaurant_names.get(str(entry["restaurant_id"]), "Negocio")
        threads.append(
            BookingChatUnreadThreadOut(
                context_type=entry["context_type"],
                context_id=entry["context_id"],
                context_code=str(entry["context_id"])[:8],
                label=f"{labels.get(entry['context_type'], 'Reserva')} · {name}",
                other_label="Cliente" if entry["role"] == "business" else name,
                unread=entry["unread"],
                last_message=entry["last_message"][:200],
                last_at=entry["last_at"],
            )
        )
    threads.sort(key=lambda row: row.last_at, reverse=True)
    return BookingChatUnreadOut(
        total=sum(row.unread for row in threads),
        threads=threads,
    )


@router.get(
    "/admin/messages",
    response_model=list[BookingChatAdminMessageOut],
)
async def admin_booking_messages(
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
        select(BookingChatMessage, User.name, Restaurant.name)
        .outerjoin(User, User.id == BookingChatMessage.sender_user_id)
        .outerjoin(Restaurant, Restaurant.id == BookingChatMessage.restaurant_id)
        .order_by(BookingChatMessage.created_at.asc())
        .limit(limit)
    )
    if include_deleted:
        pass
    elif deleted:
        stmt = stmt.where(BookingChatMessage.deleted_at.is_not(None))
    else:
        stmt = stmt.where(BookingChatMessage.deleted_at.is_(None))
    if context_type:
        if context_type not in CONTEXT_TYPES:
            raise HTTPException(status_code=400, detail="Tipo de chat no válido")
        stmt = stmt.where(BookingChatMessage.context_type == context_type)
    if context_id:
        try:
            context_uuid = uuid.UUID(context_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Reserva inválida") from None
        stmt = stmt.where(BookingChatMessage.context_id == context_uuid)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                BookingChatMessage.body.ilike(like),
                cast(BookingChatMessage.context_id, String).ilike(like),
                Restaurant.name.ilike(like),
            )
        )
    rows = (await db.execute(stmt)).all()
    return [
        BookingChatAdminMessageOut(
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
async def admin_delete_booking_message(
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    try:
        message_uuid = uuid.UUID(message_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado") from None
    message = await db.get(BookingChatMessage, message_uuid)
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    message.deleted_at = datetime.now(timezone.utc)
    message.deleted_by = current_user.id
    await db.commit()
    return {"ok": True}


@router.post("/admin/messages/{message_id}/restore")
async def admin_restore_booking_message(
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    try:
        message_uuid = uuid.UUID(message_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado") from None
    message = await db.get(BookingChatMessage, message_uuid)
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    message.deleted_at = None
    message.deleted_by = None
    await db.commit()
    return {"ok": True}
