"""Limpieza automática de chats terminados.

Reglas:
* Archivos (fotos, audios, PDF): se borran 7 días después de terminado el
  servicio.
* Mensajes de texto: se borran 30 días después de terminado el servicio.
* Si una conversación tiene mensajes reportados, no se borra completa; solo
  se conservan los archivos y mensajes reportados.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import async_session
from app.models.booking_chat_message import BookingChatMessage
from app.models.chat_flags import ChatReport
from app.models.order_chat_message import OrderChatMessage
from app.models.service_chat_message import ServiceChatMessage
from app.services.file_service import delete_upload

logger = logging.getLogger(__name__)

MEDIA_RETENTION_DAYS = 7
TEXT_RETENTION_DAYS = 30
RUN_HOUR = 3

BOOKING_KINDS = ("appointment", "rental", "lodging")
SERVICE_KINDS = ("shipment", "mandado", "reservation", "store_request")


@dataclass
class Thread:
    kind: str | None
    context_id: object
    done_at: datetime


@dataclass
class TableConfig:
    model: object
    kind_column: object | None
    context_column: object
    default_kind: str | None


TABLES = (
    TableConfig(OrderChatMessage, None, OrderChatMessage.order_id, "order"),
    TableConfig(
        BookingChatMessage,
        BookingChatMessage.context_type,
        BookingChatMessage.context_id,
        None,
    ),
    TableConfig(
        ServiceChatMessage,
        ServiceChatMessage.context_type,
        ServiceChatMessage.context_id,
        None,
    ),
)

COMPLETED_SQL = {
    "order": """
        SELECT id, updated_at AS done_at FROM orders
        WHERE status IN ('delivered', 'cancelled')
    """,
    "appointment": """
        SELECT id, CASE
            WHEN status IN ('cancelled', 'no_show') THEN updated_at
            ELSE end_at
        END AS done_at
        FROM appointments
    """,
    "rental": """
        SELECT id, booking_kind, CASE
            WHEN status IN ('cancelled', 'rejected') THEN updated_at
            ELSE end_at
        END AS done_at
        FROM rental_bookings
    """,
    "shipment": """
        SELECT id, updated_at AS done_at FROM shipments
        WHERE status IN ('delivered', 'failed', 'cancelled')
    """,
    "mandado": """
        SELECT id, updated_at AS done_at FROM mandados
        WHERE status IN ('completed', 'delivered', 'cancelled', 'delivery_failed')
    """,
    "reservation": """
        SELECT id, updated_at AS done_at FROM reservations
        WHERE status IN ('completed', 'cancelled', 'rejected', 'no_show')
    """,
    "store_request": """
        SELECT id, updated_at AS done_at FROM store_requests
        WHERE status IN ('converted', 'cancelled', 'rejected')
    """,
}


async def _threads(db: AsyncSession) -> list[Thread]:
    threads: list[Thread] = []

    rows = (await db.execute(text(COMPLETED_SQL["order"]))).mappings().all()
    threads.extend(Thread("order", row["id"], row["done_at"]) for row in rows)

    rows = (await db.execute(text(COMPLETED_SQL["appointment"]))).mappings().all()
    threads.extend(
        Thread("appointment", row["id"], row["done_at"])
        for row in rows
        if row["done_at"]
    )

    rows = (await db.execute(text(COMPLETED_SQL["rental"]))).mappings().all()
    for row in rows:
        if not row["done_at"]:
            continue
        kind = row["booking_kind"] if row["booking_kind"] in ("rental", "lodging") else "rental"
        threads.append(Thread(kind, row["id"], row["done_at"]))

    for kind in ("shipment", "mandado", "reservation", "store_request"):
        rows = (await db.execute(text(COMPLETED_SQL[kind]))).mappings().all()
        threads.extend(
            Thread(kind, row["id"], row["done_at"]) for row in rows if row["done_at"]
        )
    return threads


async def _reported_contexts(db: AsyncSession, config: TableConfig) -> set:
    """Conversaciones que tienen al menos un mensaje reportado."""
    if config.default_kind == "order":
        stmt = select(OrderChatMessage.order_id).where(
            OrderChatMessage.id.in_(
                select(ChatReport.message_id).where(ChatReport.message_kind == "order")
            )
        )
        return {str(value) for value in (await db.execute(stmt)).scalars().all()}

    kinds = (
        BOOKING_KINDS
        if config.model is BookingChatMessage
        else SERVICE_KINDS
    )
    rows = (
        await db.execute(
            select(config.kind_column, config.context_column)
            .where(
                config.model.id.in_(
                    select(ChatReport.message_id).where(
                        ChatReport.message_kind.in_(kinds)
                    )
                )
            )
            .distinct()
        )
    ).all()
    return {(row[0], str(row[1])) for row in rows}


def _kind_key(config: TableConfig, kind: str | None) -> str:
    return kind or config.default_kind or ""


async def _clean_thread(
    db: AsyncSession,
    config: TableConfig,
    kind: str | None,
    context_id,
    purge: bool,
) -> tuple[int, int]:
    conditions = [config.context_column == context_id]
    if config.kind_column is not None:
        conditions.append(config.kind_column == kind)
    kind_key = _kind_key(config, kind)

    reported_ids = set(
        (
            await db.execute(
                select(ChatReport.message_id).where(
                    ChatReport.message_kind == kind_key
                )
            )
        ).scalars().all()
    )
    messages = list(
        (
            await db.execute(
                select(config.model).where(
                    *conditions,
                    config.model.attachment_url.is_not(None),
                )
            )
        ).scalars().all()
    )
    removed_files = 0
    for message in messages:
        if message.id in reported_ids:
            continue
        await delete_upload(message.attachment_url, db=db)
        removed_files += 1

    if purge:
        removed_messages = (
            await db.execute(delete(config.model).where(*conditions))
        ).rowcount or 0
        return removed_files, int(removed_messages)

    if messages:
        removable = [message.id for message in messages if message.id not in reported_ids]
        if removable:
            await db.execute(
                update(config.model)
                .where(config.model.id.in_(removable))
                .values(attachment_url=None, attachment_type=None)
            )
    return removed_files, 0


async def cleanup_old_chats(
    db: AsyncSession, now: datetime | None = None
) -> dict:
    """Borra archivos y textos de conversaciones terminadas.

    Es idempotente: se puede ejecutar varias veces al día sin efectos extra.
    """
    now = now or datetime.now(timezone.utc)
    media_cutoff = now - timedelta(days=MEDIA_RETENTION_DAYS)
    text_cutoff = now - timedelta(days=TEXT_RETENTION_DAYS)

    threads = await _threads(db)
    by_table: dict[int, list[Thread]] = {id(config): [] for config in TABLES}
    for thread in threads:
        if thread.kind == "order":
            by_table[id(TABLES[0])].append(thread)
        elif thread.kind in BOOKING_KINDS:
            by_table[id(TABLES[1])].append(thread)
        elif thread.kind in SERVICE_KINDS:
            by_table[id(TABLES[2])].append(thread)

    stats = {"files": 0, "messages": 0, "threads": 0}
    for config in TABLES:
        reported = await _reported_contexts(db, config)
        for thread in by_table[id(config)]:
            if thread.done_at > media_cutoff:
                continue
            context_key = (
                str(thread.context_id)
                if config.default_kind == "order"
                else (thread.kind, str(thread.context_id))
            )
            purge = thread.done_at <= text_cutoff and context_key not in reported
            files, messages = await _clean_thread(
                db, config, thread.kind, thread.context_id, purge
            )
            if files or messages:
                stats["threads"] += 1
                stats["files"] += files
                stats["messages"] += messages

    await db.commit()
    if stats["files"] or stats["messages"]:
        logger.info(
            "Limpieza de chats: %s archivos, %s mensajes, %s conversaciones",
            stats["files"],
            stats["messages"],
            stats["threads"],
        )
    return stats


def _seconds_until_next_run() -> float:
    tz = ZoneInfo("America/Mexico_City")
    current = datetime.now(tz)
    target = current.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return (target - current).total_seconds()


async def chat_cleanup_loop() -> None:
    # Se ejecuta unos minutos después de cada arranque y luego cada día.
    await asyncio.sleep(600)
    while True:
        try:
            async with async_session() as db:
                await cleanup_old_chats(db)
        except Exception:
            logger.exception("No se pudo ejecutar la limpieza de chats")
        await asyncio.sleep(_seconds_until_next_run())
