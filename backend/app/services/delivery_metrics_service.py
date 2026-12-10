"""Métricas de reparto por repartidor y periodo.

Se apoya en las marcas de tiempo que ya guarda cada pedido:
colocación, listo, recogido y entregado. No crea turnos ni horarios.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.user import User
from app.services.courier_limits import active_service_count
from app.services.order_service import get_setting_value
from app.services.schedule_service import get_timezone, local_today

STATUS_LABELS = {
    "delivered": "Entregado",
    "cancelled": "Cancelado",
    "delivery_failed": "No entregado",
}


def _money(value) -> str:
    return f"{float(value or 0):.2f}"


def _minutes(start, end) -> float | None:
    if not start or not end:
        return None
    value = (end - start).total_seconds() / 60
    return round(max(value, 0), 1)


def _avg(values: list[float | None]) -> float | None:
    real = [value for value in values if value is not None]
    if not real:
        return None
    return round(sum(real) / len(real), 1)


async def delivery_metrics(
    db: AsyncSession,
    date_from: date | None = None,
    date_to: date | None = None,
    courier_id: str | None = None,
) -> dict:
    today = await local_today(db)
    date_to = date_to or today
    date_from = date_from or (date_to - timedelta(days=29))
    if date_from > date_to:
        raise HTTPException(
            status_code=400,
            detail="La fecha inicial no puede ser mayor a la final",
        )
    try:
        late_minutes = int(await get_setting_value(db, "DELIVERY_LATE_MINUTES", "60"))
    except (TypeError, ValueError):
        late_minutes = 60
    late_minutes = max(1, late_minutes)

    tz = await get_timezone(db)
    start = datetime.combine(date_from, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(
        date_to + timedelta(days=1), time.min, tzinfo=tz
    ).astimezone(timezone.utc)

    courier_stmt = select(DeliveryPerson, User).join(
        User, User.id == DeliveryPerson.user_id
    )
    if courier_id:
        try:
            courier_uuid = uuid.UUID(courier_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Repartidor inválido") from None
        courier_stmt = courier_stmt.where(DeliveryPerson.id == courier_uuid)
    couriers = (await db.execute(courier_stmt)).all()
    courier_ids = [dp.id for dp, _user in couriers]
    if not courier_ids:
        return {
            "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
            "late_minutes": late_minutes,
            "totals": {},
            "couriers": [],
            "daily": [],
            "slowest": [],
        }

    delivered = list(
        (
            await db.execute(
                select(Order).where(
                    Order.delivery_person_id.in_(courier_ids),
                    Order.status == "delivered",
                    Order.delivered_at >= start,
                    Order.delivered_at < end,
                )
            )
        ).scalars().all()
    )
    closed = list(
        (
            await db.execute(
                select(Order).where(
                    Order.delivery_person_id.in_(courier_ids),
                    Order.status.in_(("cancelled", "delivery_failed")),
                    or_(
                        and_(
                            Order.cancelled_at >= start,
                            Order.cancelled_at < end,
                        ),
                        and_(
                            Order.cancelled_at.is_(None),
                            Order.placed_at >= start,
                            Order.placed_at < end,
                        ),
                    ),
                )
            )
        ).scalars().all()
    )

    courier_rows: dict[str, dict] = {}
    for dp, user in couriers:
        courier_rows[str(dp.id)] = {
            "id": str(dp.id),
            "name": user.name or user.email,
            "phone": user.phone,
            "rating": f"{float(dp.rating or 0):.1f}",
            "is_available": bool(dp.is_available),
            "deliveries": 0,
            "pickup_minutes": [],
            "delivery_minutes": [],
            "total_minutes": [],
            "late": 0,
            "cancelled": 0,
            "failed": 0,
            "cash_collected": Decimal("0.00"),
            "earnings": Decimal("0.00"),
            "active_services": 0,
            "last_seen_at": user.last_seen_at.isoformat() if user.last_seen_at else None,
        }

    daily: dict[str, dict] = {}
    day = date_from
    while day <= date_to:
        daily[day.isoformat()] = {
            "date": day.isoformat(),
            "deliveries": 0,
            "delivery_minutes": [],
            "total_minutes": [],
            "late": 0,
        }
        day += timedelta(days=1)
    slowest = []

    for order in delivered:
        row = courier_rows.get(str(order.delivery_person_id))
        if not row:
            continue
        pickup_base = (
            order.awaiting_courier_at
            or order.ready_at
            or order.confirmed_at
            or order.placed_at
        )
        pickup_minutes = _minutes(pickup_base, order.picked_up_at)
        delivery_minutes = _minutes(order.picked_up_at, order.delivered_at)
        total_minutes = _minutes(order.placed_at, order.delivered_at)
        late = bool(total_minutes is not None and total_minutes > late_minutes)

        row["deliveries"] += 1
        row["pickup_minutes"].append(pickup_minutes)
        row["delivery_minutes"].append(delivery_minutes)
        row["total_minutes"].append(total_minutes)
        if late:
            row["late"] += 1
        if order.payment_method == "cash":
            row["cash_collected"] += (order.total or Decimal("0")) + (
                order.recharge_total or Decimal("0")
            )
        row["earnings"] += order.delivery_earnings or Decimal("0")

        delivered_at = (
            order.delivered_at.astimezone(tz)
            if order.delivered_at.tzinfo
            else order.delivered_at
        )
        day_row = daily.get(delivered_at.date().isoformat())
        if day_row:
            day_row["deliveries"] += 1
            day_row["delivery_minutes"].append(delivery_minutes)
            day_row["total_minutes"].append(total_minutes)
            if late:
                day_row["late"] += 1

        if total_minutes is not None:
            slowest.append(
                {
                    "order_id": str(order.id),
                    "order_code": str(order.id)[:8],
                    "courier_name": row["name"],
                    "date": order.delivered_at.isoformat() if order.delivered_at else None,
                    "total_minutes": total_minutes,
                    "delivery_minutes": delivery_minutes,
                    "pickup_minutes": pickup_minutes,
                    "total": _money(order.total),
                }
            )

    for order in closed:
        closed_at = order.cancelled_at or order.placed_at
        if not closed_at or closed_at < start or closed_at >= end:
            continue
        row = courier_rows.get(str(order.delivery_person_id))
        if not row:
            continue
        if order.status == "cancelled":
            row["cancelled"] += 1
        else:
            row["failed"] += 1

    for row in courier_rows.values():
        active = await active_service_count(db, row["id"])
        row["active_services"] = active
        row["avg_pickup_minutes"] = _avg(row.pop("pickup_minutes"))
        row["avg_delivery_minutes"] = _avg(row.pop("delivery_minutes"))
        row["avg_total_minutes"] = _avg(row.pop("total_minutes"))
        row["on_time_rate"] = (
            round((row["deliveries"] - row["late"]) / row["deliveries"] * 100, 1)
            if row["deliveries"]
            else 0.0
        )
        row["cash_collected"] = _money(row["cash_collected"])
        row["earnings"] = _money(row["earnings"])

    daily_rows = []
    for row in daily.values():
        daily_rows.append(
            {
                "date": row["date"],
                "deliveries": row["deliveries"],
                "avg_delivery_minutes": _avg(row.pop("delivery_minutes")),
                "avg_total_minutes": _avg(row.pop("total_minutes")),
                "late": row["late"],
            }
        )

    rows = [row for row in courier_rows.values() if row["deliveries"] or row["cancelled"] or row["failed"]]
    rows.sort(key=lambda row: (-row["deliveries"], row["avg_total_minutes"] or 0))
    slowest.sort(key=lambda item: item["total_minutes"], reverse=True)

    deliveries_total = sum(row["deliveries"] for row in rows)
    late_total = sum(row["late"] for row in rows)
    totals = {
        "deliveries": deliveries_total,
        "couriers": len(rows),
        "late": late_total,
        "on_time_rate": (
            round((deliveries_total - late_total) / deliveries_total * 100, 1)
            if deliveries_total
            else 0.0
        ),
        "cancelled": sum(row["cancelled"] for row in rows),
        "failed": sum(row["failed"] for row in rows),
        "cash_collected": _money(
            sum((Decimal(row["cash_collected"]) for row in rows), Decimal("0.00"))
        ),
        "earnings": _money(
            sum((Decimal(row["earnings"]) for row in rows), Decimal("0.00"))
        ),
        "avg_pickup_minutes": _avg(
            [row["avg_pickup_minutes"] for row in rows]
        ),
        "avg_delivery_minutes": _avg(
            [row["avg_delivery_minutes"] for row in rows]
        ),
        "avg_total_minutes": _avg(
            [row["avg_total_minutes"] for row in rows]
        ),
    }

    return {
        "period": {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
        },
        "late_minutes": late_minutes,
        "totals": totals,
        "couriers": rows,
        "daily": daily_rows,
        "slowest": slowest[:15],
    }
