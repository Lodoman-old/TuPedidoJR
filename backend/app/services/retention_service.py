"""Retención de clientes para el panel de analítica.

Se apoya en pedidos entregados. No requiere una tabla nueva: agrupa por
``user_id`` y usa la primera y última compra de cada cliente.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order
from app.models.user import User
from app.services.analytics_service import analytics_range, analytics_scope
from app.services.schedule_service import get_timezone

MONTH_LABELS = [
    "ene", "feb", "mar", "abr", "may", "jun",
    "jul", "ago", "sep", "oct", "nov", "dic",
]


def _money(value) -> str:
    return f"{float(value or 0):.2f}"


def _pct(value: float) -> float:
    return round(float(value or 0), 1)


def _month_key(value: datetime) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def _month_label(value: datetime) -> str:
    return f"{MONTH_LABELS[value.month - 1]} {value.year}"


def _shift_month(value: date, offset: int) -> date:
    month = value.month - 1 + offset
    year = value.year + month // 12
    month = month % 12 + 1
    return date(year, month, 1)


async def _customer_stats(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    previous_start: datetime,
    restaurant_ids: list | None,
) -> dict:
    stmt = select(Order).where(
        Order.status == "delivered",
        Order.delivered_at.is_not(None),
        Order.delivered_at < end,
    )
    if restaurant_ids:
        stmt = stmt.where(Order.restaurant_id.in_(restaurant_ids))
    orders = list((await db.execute(stmt.order_by(Order.delivered_at.asc()))).scalars().all())
    tz = await get_timezone(db)

    stats: dict[str, dict] = {}
    current: dict[str, dict] = {}
    previous: dict[str, dict] = {}
    month_orders: dict[str, set[str]] = {}

    for order in orders:
        if not order.user_id or not order.delivered_at:
            continue
        user_id = str(order.user_id)
        delivered = order.delivered_at
        revenue = Decimal(str(order.total or 0))
        entry = stats.setdefault(
            user_id,
            {
                "first": delivered,
                "last": delivered,
                "orders": 0,
                "revenue": Decimal("0.00"),
            },
        )
        entry["last"] = max(entry["last"], delivered)
        entry["first"] = min(entry["first"], delivered)
        entry["orders"] += 1
        entry["revenue"] += revenue

        if start <= delivered < end:
            row = current.setdefault(user_id, {"orders": 0, "revenue": Decimal("0.00")})
            row["orders"] += 1
            row["revenue"] += revenue
        if previous_start <= delivered < start:
            row = previous.setdefault(user_id, {"orders": 0, "revenue": Decimal("0.00")})
            row["orders"] += 1
            row["revenue"] += revenue

        local = delivered.astimezone(tz) if delivered.tzinfo else delivered
        month_orders.setdefault(user_id, set()).add(_month_key(local))

    return {
        "stats": stats,
        "current": current,
        "previous": previous,
        "month_orders": month_orders,
    }


async def retention_report(
    db: AsyncSession,
    current_user: User,
    date_from: date | None = None,
    date_to: date | None = None,
    restaurant_id: str | None = None,
) -> dict:
    restaurant_ids, single = await analytics_scope(db, current_user, restaurant_id)
    start, end, date_from, date_to, _tz_key = await analytics_range(
        db, date_from, date_to
    )
    if date_from > date_to:
        raise HTTPException(
            status_code=400,
            detail="La fecha inicial no puede ser mayor a la final",
        )
    span = end - start
    previous_start = start - span
    data = await _customer_stats(
        db, start, end, previous_start, restaurant_ids
    )
    stats = data["stats"]
    current = data["current"]
    previous = data["previous"]
    month_orders = data["month_orders"]

    active = len(current)
    new = sum(1 for user_id in current if stats[user_id]["first"] >= start)
    recurring = sum(1 for user_id in current if current[user_id]["orders"] >= 2)
    revenue = sum((row["revenue"] for row in current.values()), Decimal("0.00"))
    orders_count = sum(row["orders"] for row in current.values())

    prev_active = len(previous)
    prev_new = sum(1 for user_id in previous if stats[user_id]["first"] >= previous_start)
    prev_recurring = sum(
        1 for user_id in previous if previous[user_id]["orders"] >= 2
    )
    prev_revenue = sum(
        (row["revenue"] for row in previous.values()), Decimal("0.00")
    )
    prev_orders = sum(row["orders"] for row in previous.values())

    repeat_rate = (recurring / active * 100) if active else 0.0
    prev_repeat_rate = (prev_recurring / prev_active * 100) if prev_active else 0.0
    avg_orders = (orders_count / active) if active else 0.0
    avg_value = (revenue / active) if active else Decimal("0.00")
    historical_value = (
        sum((row["revenue"] for row in stats.values()), Decimal("0.00"))
        / len(stats)
        if stats
        else Decimal("0.00")
    )

    cutoff = end - timedelta(days=30)
    at_risk_ids = [
        user_id
        for user_id, row in stats.items()
        if row["last"] < cutoff
    ]
    at_risk_ids.sort(key=lambda user_id: stats[user_id]["revenue"], reverse=True)

    customer_ids = list({
        *current.keys(),
        *at_risk_ids[:50],
    })
    names = {}
    if customer_ids:
        rows = (
            await db.execute(
                select(User.id, User.name, User.email).where(User.id.in_(customer_ids))
            )
        ).all()
        names = {
            str(row.id): (row.name or row.email or "Cliente") for row in rows
        }

    top_customers = sorted(
        current.items(),
        key=lambda item: item[1]["revenue"],
        reverse=True,
    )[:15]
    top_customer_rows = [
        {
            "name": names.get(user_id, "Cliente"),
            "orders": row["orders"],
            "revenue": _money(row["revenue"]),
            "last_order": stats[user_id]["last"].isoformat(),
            "first_order": stats[user_id]["first"].isoformat(),
        }
        for user_id, row in top_customers
    ]

    tz = await get_timezone(db)
    at_risk_rows = []
    for user_id in at_risk_ids[:50]:
        row = stats[user_id]
        last = row["last"].astimezone(tz) if row["last"].tzinfo else row["last"]
        at_risk_rows.append(
            {
                "name": names.get(user_id, "Cliente"),
                "last_order": last.isoformat(),
                "days_since": int((end - row["last"]).total_seconds() // 86400),
                "orders": row["orders"],
                "revenue": _money(row["revenue"]),
            }
        )

    cohort_months = []
    cursor = _shift_month(date_to, -5)
    for offset in range(6):
        month = _shift_month(cursor, offset)
        cohort_months.append(month)
    cohort_rows = []
    for cohort_month in cohort_months:
        cohort_key = f"{cohort_month.year:04d}-{cohort_month.month:02d}"
        members = [
            user_id
            for user_id, row in stats.items()
            if _month_key(row["first"].astimezone(tz) if row["first"].tzinfo else row["first"])
            == cohort_key
        ]
        if not members:
            continue
        retention = []
        cursor_month = cohort_month
        while cursor_month <= date_to:
            key = f"{cursor_month.year:04d}-{cursor_month.month:02d}"
            retained = sum(
                1 for user_id in members if key in month_orders.get(user_id, set())
            )
            retention.append(
                {
                    "month": key,
                    "label": _month_label(datetime(cursor_month.year, cursor_month.month, 1)),
                    "count": retained,
                    "rate": _pct(retained / len(members) * 100),
                }
            )
            cursor_month = _shift_month(cursor_month, 1)
        cohort_rows.append(
            {
                "month": cohort_key,
                "label": _month_label(datetime(cohort_month.year, cohort_month.month, 1)),
                "size": len(members),
                "retention": retention,
            }
        )

    scope = {
        "restaurant_id": str(single.id) if single else None,
        "restaurant_name": single.name if single else None,
        "business_type": single.business_type if single else None,
    }
    return {
        "period": {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "days": (date_to - date_from).days + 1,
        },
        "scope": scope,
        "totals": {
            "active_customers": active,
            "new_customers": new,
            "recurring_customers": recurring,
            "repeat_rate": _pct(repeat_rate),
            "orders": orders_count,
            "revenue": _money(revenue),
            "orders_per_customer": round(avg_orders, 1),
            "value_per_customer": _money(avg_value),
            "historical_value_avg": _money(historical_value),
            "at_risk": len(at_risk_ids),
        },
        "previous": {
            "active_customers": prev_active,
            "new_customers": prev_new,
            "recurring_customers": prev_recurring,
            "repeat_rate": _pct(prev_repeat_rate),
            "orders": prev_orders,
            "revenue": _money(prev_revenue),
        },
        "compare": {
            "active_delta": active - prev_active,
            "new_delta": new - prev_new,
            "recurring_delta": recurring - prev_recurring,
            "repeat_rate_delta": _pct(repeat_rate - prev_repeat_rate),
            "revenue_delta": _money(revenue - prev_revenue),
            "orders_delta": orders_count - prev_orders,
        },
        "cohorts": cohort_rows,
        "top_customers": top_customer_rows,
        "at_risk_customers": at_risk_rows,
    }
