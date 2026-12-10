"""Acciones transversales del chat: escribiendo, silenciar, reportar y borrar."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.booking_chat import CONTEXT_TYPES as BOOKING_CONTEXT_TYPES
from app.api.v1.booking_chat import _context as _booking_context
from app.api.v1.chat import _access as _order_access
from app.api.v1.service_chat import CONTEXT_TYPES as SERVICE_CONTEXT_TYPES
from app.api.v1.service_chat import _context as _service_context
from app.db.session import get_db
from app.models.booking_chat_message import BookingChatMessage
from app.models.chat_flags import ChatMute, ChatReport
from app.models.delivery_person import DeliveryPerson
from app.models.order_chat_message import OrderChatMessage
from app.models.service_chat_message import ServiceChatMessage
from app.models.user import User
from app.services.chat_realtime import publish
from app.services.push_service import _restaurant_user_ids

router = APIRouter()

BOOKING_KINDS = set(BOOKING_CONTEXT_TYPES)
SERVICE_KINDS = set(SERVICE_CONTEXT_TYPES)
ALL_KINDS = {"order", *BOOKING_KINDS, *SERVICE_KINDS}


class ThreadRefIn(BaseModel):
    kind: str = Field(max_length=30)
    ref: str = Field(max_length=60)
    channel: str | None = Field(default=None, max_length=20)


class MuteIn(ThreadRefIn):
    muted: bool = True


class ReportIn(ThreadRefIn):
    message_id: uuid.UUID
    reason: str | None = Field(default=None, max_length=300)


class MuteOut(BaseModel):
    muted: bool


def scope_for(kind: str, ref: str, channel: str | None) -> str:
    return f"{kind}:{ref}:{channel or ''}"


async def _thread(
    db: AsyncSession,
    kind: str,
    ref: str,
    channel: str | None,
    user: User,
) -> dict:
    if kind not in ALL_KINDS:
        raise HTTPException(status_code=400, detail="Tipo de chat no válido")
    if kind == "order":
        order, role = await _order_access(db, ref, channel or "", user)
        return {
            "model": OrderChatMessage,
            "filters": (
                OrderChatMessage.order_id == order.id,
                OrderChatMessage.channel == channel,
            ),
            "role": role,
            "item": order,
            "kind": kind,
            "channel": channel,
            "restaurant_id": order.restaurant_id,
        }
    if kind in BOOKING_KINDS:
        context_type, restaurant_id, role, item = await _booking_context(
            db, kind, ref, user
        )
        return {
            "model": BookingChatMessage,
            "filters": (
                BookingChatMessage.context_type == context_type,
                BookingChatMessage.context_id == item.id,
            ),
            "role": role,
            "item": item,
            "kind": kind,
            "restaurant_id": restaurant_id,
        }
    context = await _service_context(db, kind, ref, user)
    item = context["item"]
    return {
        "model": ServiceChatMessage,
        "filters": (
            ServiceChatMessage.context_type == kind,
            ServiceChatMessage.context_id == item.id,
        ),
        "role": context["role"],
        "item": item,
        "kind": kind,
        "restaurant_id": context["restaurant_id"],
        "client_user_id": context["client_user_id"],
        "courier_user_id": context["courier_user_id"],
    }


async def _recipients(db: AsyncSession, thread: dict) -> set:
    role = thread["role"]
    kind = thread["kind"]
    item = thread["item"]

    if kind == "order":
        business = await _restaurant_user_ids(db, thread["restaurant_id"])
        courier_user_id = None
        if item.delivery_person_id:
            courier = await db.get(DeliveryPerson, item.delivery_person_id)
            courier_user_id = courier.user_id if courier else None
        channel = thread["channel"]
        if channel == "business":
            return business if role == "customer" else {item.user_id}
        if channel == "courier":
            if role == "courier":
                return {item.user_id}
            return {courier_user_id} if courier_user_id else set()
        if role == "business":
            return {courier_user_id} if courier_user_id else set()
        if role == "courier":
            return business
        return set()

    if kind in BOOKING_KINDS:
        business = await _restaurant_user_ids(db, thread["restaurant_id"])
        return business if role == "customer" else {item.client_user_id}

    context_type = kind
    if context_type == "shipment":
        business = await _restaurant_user_ids(db, thread["restaurant_id"])
        return business if role == "courier" else (
            {thread["courier_user_id"]} if thread["courier_user_id"] else set()
        )
    if context_type == "mandado":
        return (
            {thread["courier_user_id"]}
            if role == "customer" and thread["courier_user_id"]
            else {item.user_id}
        )
    business = await _restaurant_user_ids(db, thread["restaurant_id"])
    return business if role == "customer" else {thread["client_user_id"]}


def _clean_ids(user_ids: set, sender_id) -> set:
    return {uid for uid in user_ids if uid and uid != sender_id}


@router.post("/typing")
async def send_typing(
    body: ThreadRefIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    thread = await _thread(
        db, body.kind, body.ref, body.channel, current_user
    )
    recipients = _clean_ids(await _recipients(db, thread), current_user.id)
    await publish(
        recipients,
        {
            "type": "typing",
            "kind": body.kind,
            "ref": body.ref,
            "channel": body.channel,
            "role": thread["role"],
        },
    )
    return {"ok": True}


@router.get("/mute", response_model=MuteOut)
async def get_mute(
    kind: str = Query(max_length=30),
    ref: str = Query(max_length=60),
    channel: str | None = Query(default=None, max_length=20),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _thread(db, kind, ref, channel, current_user)
    muted = await db.scalar(
        select(ChatMute.id).where(
            ChatMute.user_id == current_user.id,
            ChatMute.scope == scope_for(kind, ref, channel),
        )
    )
    return MuteOut(muted=bool(muted))


@router.post("/mute", response_model=MuteOut)
async def set_mute(
    body: MuteIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _thread(db, body.kind, body.ref, body.channel, current_user)
    scope = scope_for(body.kind, body.ref, body.channel)
    existing = await db.scalar(
        select(ChatMute).where(
            ChatMute.user_id == current_user.id,
            ChatMute.scope == scope,
        )
    )
    if body.muted and not existing:
        db.add(ChatMute(user_id=current_user.id, scope=scope))
        await db.commit()
    elif not body.muted and existing:
        await db.delete(existing)
        await db.commit()
    return MuteOut(muted=body.muted)


@router.post("/report")
async def report_message(
    body: ReportIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    thread = await _thread(
        db, body.kind, body.ref, body.channel, current_user
    )
    message = await db.scalar(
        select(thread["model"]).where(
            thread["model"].id == body.message_id,
            *thread["filters"],
        )
    )
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    if message.sender_user_id == current_user.id:
        raise HTTPException(
            status_code=400, detail="No puedes reportar tu propio mensaje"
        )
    existing = await db.scalar(
        select(ChatReport).where(
            ChatReport.message_kind == body.kind,
            ChatReport.message_id == body.message_id,
            ChatReport.reporter_user_id == current_user.id,
        )
    )
    if not existing:
        db.add(
            ChatReport(
                message_kind=body.kind,
                message_id=body.message_id,
                reporter_user_id=current_user.id,
                reason=(body.reason or "").strip() or None,
            )
        )
        await db.commit()
    return {"ok": True}


@router.delete("/messages/{kind}/{message_id}")
async def delete_own_message(
    kind: str,
    message_id: str,
    ref: str = Query(max_length=60),
    channel: str | None = Query(default=None, max_length=20),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    thread = await _thread(db, kind, ref, channel, current_user)
    try:
        message_uuid = uuid.UUID(message_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado") from None
    message = await db.scalar(
        select(thread["model"]).where(
            thread["model"].id == message_uuid,
            *thread["filters"],
        )
    )
    if not message:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    if message.sender_user_id != current_user.id:
        raise HTTPException(
            status_code=403, detail="Solo puedes borrar tus propios mensajes"
        )
    message.deleted_at = datetime.now(timezone.utc)
    message.deleted_by = current_user.id
    await db.commit()
    return {"ok": True}
