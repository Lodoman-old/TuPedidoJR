"""Listado de conversaciones para moderación agrupado por tipo."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.appointment import Appointment
from app.models.order import Order
from app.models.rental_booking import RentalBooking
from app.models.reservation import Reservation
from app.models.restaurant import Restaurant
from app.models.shipment import Shipment
from app.models.store_request import StoreRequest
from app.models.user import User

router = APIRouter()

TYPE_LABELS = {
    "order": "Pedido",
    "appointment": "Cita",
    "rental": "Renta",
    "lodging": "Alojamiento",
    "shipment": "Envío",
    "mandado": "Mandado",
    "reservation": "Reservación",
    "store_request": "Solicitud",
}
ORDER_CHANNEL_LABELS = {
    "business": "Negocio",
    "courier": "Repartidor",
    "business_courier": "Negocio ↔ Repartidor",
}


async def _order_threads(db: AsyncSession) -> list[dict]:
    latest = (
        await db.execute(
            text(
                """
                SELECT DISTINCT ON (order_id, channel)
                       order_id, channel, body, attachment_url, created_at
                FROM order_chat_messages
                ORDER BY order_id, channel, created_at DESC
                """
            )
        )
    ).mappings().all()
    counts = (
        await db.execute(
            text(
                """
                SELECT order_id, channel, count(*) AS total,
                       count(*) FILTER (WHERE deleted_at IS NOT NULL) AS deleted
                FROM order_chat_messages
                GROUP BY order_id, channel
                """
            )
        )
    ).mappings().all()
    count_map = {
        (str(row["order_id"]), row["channel"]): row for row in counts
    }
    report_map = {
        (str(row["order_id"]), row["channel"]): int(row["reports"] or 0)
        for row in (
            await db.execute(
                text(
                    """
                    SELECT m.order_id, m.channel, count(r.id) AS reports
                    FROM chat_reports r
                    JOIN order_chat_messages m ON m.id = r.message_id
                    WHERE r.message_kind = 'order'
                    GROUP BY m.order_id, m.channel
                    """
                )
            )
        ).mappings().all()
    }
    order_ids = list({row["order_id"] for row in latest})
    labels = {}
    if order_ids:
        rows = (
            await db.execute(
                select(Order.id, Restaurant.name)
                .join(Restaurant, Restaurant.id == Order.restaurant_id)
                .where(Order.id.in_(order_ids))
            )
        ).all()
        labels = {str(row.id): row.name for row in rows}

    result = []
    for row in latest:
        key = (str(row["order_id"]), row["channel"])
        count = count_map.get(key)
        result.append(
            {
                "kind": "order",
                "thread_id": str(row["order_id"]),
                "channel": row["channel"],
                "label": f"Pedido #{str(row['order_id'])[:8]}",
                "subtitle": labels.get(str(row["order_id"]), ""),
                "last_message": row["body"] or (
                    "Foto" if row["attachment_url"] else "Mensaje"
                ),
                "last_at": row["created_at"].isoformat() if row["created_at"] else None,
                "messages": int(count["total"] or 0) if count else 0,
                "deleted_messages": int(count["deleted"] or 0) if count else 0,
                "reports": report_map.get(key, 0),
            }
        )
    return result


async def _booking_threads(db: AsyncSession) -> list[dict]:
    latest = (
        await db.execute(
            text(
                """
                SELECT DISTINCT ON (context_type, context_id)
                       context_type, context_id, body, attachment_url, created_at
                FROM booking_chat_messages
                ORDER BY context_type, context_id, created_at DESC
                """
            )
        )
    ).mappings().all()
    counts = (
        await db.execute(
            text(
                """
                SELECT context_type, context_id, count(*) AS total,
                       count(*) FILTER (WHERE deleted_at IS NOT NULL) AS deleted
                FROM booking_chat_messages
                GROUP BY context_type, context_id
                """
            )
        )
    ).mappings().all()
    count_map = {
        (row["context_type"], str(row["context_id"])): row for row in counts
    }
    booking_report_map = {
        (row["context_type"], str(row["context_id"])): int(row["reports"] or 0)
        for row in (
            await db.execute(
                text(
                    """
                    SELECT m.context_type, m.context_id, count(r.id) AS reports
                    FROM chat_reports r
                    JOIN booking_chat_messages m ON m.id = r.message_id
                    WHERE r.message_kind IN ('appointment', 'rental', 'lodging')
                    GROUP BY m.context_type, m.context_id
                    """
                )
            )
        ).mappings().all()
    }

    appointment_ids = [
        row["context_id"] for row in latest if row["context_type"] == "appointment"
    ]
    booking_ids = [
        row["context_id"] for row in latest if row["context_type"] in ("rental", "lodging")
    ]
    labels: dict[str, str] = {}
    if appointment_ids:
        rows = (
            await db.execute(
                select(Appointment.id, Restaurant.name)
                .join(Restaurant, Restaurant.id == Appointment.restaurant_id)
                .where(Appointment.id.in_(appointment_ids))
            )
        ).all()
        labels.update({str(row.id): row.name for row in rows})
    if booking_ids:
        rows = (
            await db.execute(
                select(RentalBooking.id, Restaurant.name)
                .join(Restaurant, Restaurant.id == RentalBooking.restaurant_id)
                .where(RentalBooking.id.in_(booking_ids))
            )
        ).all()
        labels.update({str(row.id): row.name for row in rows})

    result = []
    for row in latest:
        context_type = row["context_type"]
        key = (context_type, str(row["context_id"]))
        count = count_map.get(key)
        result.append(
            {
                "kind": context_type,
                "thread_id": str(row["context_id"]),
                "channel": None,
                "label": f"{TYPE_LABELS.get(context_type, 'Reserva')} #{str(row['context_id'])[:8]}",
                "subtitle": labels.get(str(row["context_id"]), ""),
                "last_message": row["body"] or (
                    "Foto" if row["attachment_url"] else "Mensaje"
                ),
                "last_at": row["created_at"].isoformat() if row["created_at"] else None,
                "messages": int(count["total"] or 0) if count else 0,
                "deleted_messages": int(count["deleted"] or 0) if count else 0,
                "reports": booking_report_map.get(key, 0),
            }
        )
    return result


async def _service_threads(db: AsyncSession) -> list[dict]:
    latest = (
        await db.execute(
            text(
                """
                SELECT DISTINCT ON (context_type, context_id)
                       context_type, context_id, body, attachment_url, created_at
                FROM service_chat_messages
                ORDER BY context_type, context_id, created_at DESC
                """
            )
        )
    ).mappings().all()
    counts = (
        await db.execute(
            text(
                """
                SELECT context_type, context_id, count(*) AS total,
                       count(*) FILTER (WHERE deleted_at IS NOT NULL) AS deleted
                FROM service_chat_messages
                GROUP BY context_type, context_id
                """
            )
        )
    ).mappings().all()
    count_map = {
        (row["context_type"], str(row["context_id"])): row for row in counts
    }
    service_report_map = {
        (row["context_type"], str(row["context_id"])): int(row["reports"] or 0)
        for row in (
            await db.execute(
                text(
                    """
                    SELECT m.context_type, m.context_id, count(r.id) AS reports
                    FROM chat_reports r
                    JOIN service_chat_messages m ON m.id = r.message_id
                    WHERE r.message_kind IN (
                        'shipment', 'mandado', 'reservation', 'store_request'
                    )
                    GROUP BY m.context_type, m.context_id
                    """
                )
            )
        ).mappings().all()
    }
    restaurant_ids = {
        row["context_id"]
        for row in latest
        if row["context_type"] in ("shipment", "reservation", "store_request")
    }
    labels: dict[str, str] = {}
    if restaurant_ids:
        rows = (
            await db.execute(
                select(Reservation.id, Restaurant.name)
                .join(Restaurant, Restaurant.id == Reservation.restaurant_id)
                .where(Reservation.id.in_(restaurant_ids))
            )
        ).all()
        labels.update({str(row.id): row.name for row in rows})
    if restaurant_ids:
        rows = (
            await db.execute(
                select(Shipment.id, Restaurant.name)
                .join(Restaurant, Restaurant.id == Shipment.store_id)
                .where(Shipment.id.in_(restaurant_ids))
            )
        ).all()
        labels.update({str(row.id): row.name for row in rows})
    if restaurant_ids:
        rows = (
            await db.execute(
                select(StoreRequest.id, Restaurant.name)
                .join(Restaurant, Restaurant.id == StoreRequest.store_id)
                .where(StoreRequest.id.in_(restaurant_ids))
            )
        ).all()
        labels.update({str(row.id): row.name for row in rows})

    result = []
    for row in latest:
        context_type = row["context_type"]
        key = (context_type, str(row["context_id"]))
        count = count_map.get(key)
        result.append(
            {
                "kind": context_type,
                "thread_id": str(row["context_id"]),
                "channel": None,
                "label": f"{TYPE_LABELS.get(context_type, 'Servicio')} #{str(row['context_id'])[:8]}",
                "subtitle": labels.get(str(row["context_id"]), ""),
                "last_message": row["body"] or (
                    "Foto" if row["attachment_url"] else "Mensaje"
                ),
                "last_at": row["created_at"].isoformat() if row["created_at"] else None,
                "messages": int(count["total"] or 0) if count else 0,
                "deleted_messages": int(count["deleted"] or 0) if count else 0,
                "reports": service_report_map.get(key, 0),
            }
        )
    return result


@router.get("/threads")
async def chat_threads(
    q: str | None = Query(default=None, max_length=100),
    kind: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    order_rows = await _order_threads(db)
    booking_rows = await _booking_threads(db)
    service_rows = await _service_threads(db)
    rows = order_rows + booking_rows + service_rows
    if kind and kind != "all":
        rows = [row for row in rows if row["kind"] == kind]
    if q:
        needle = q.strip().lower()
        rows = [
            row
            for row in rows
            if needle in (row["label"] or "").lower()
            or needle in (row["subtitle"] or "").lower()
            or needle in (row["last_message"] or "").lower()
        ]
    rows.sort(
        key=lambda row: row["last_at"] or "",
        reverse=True,
    )
    total = len(rows)
    start = (page - 1) * per_page
    end = start + per_page
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max(1, (total + per_page - 1) // per_page),
        "items": rows[start:end],
    }
