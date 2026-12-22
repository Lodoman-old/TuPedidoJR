"""Analítica de negocio: embudo, ventas, productos, citas, rentas y estancias.

Fuentes de datos:

* ``orders`` y ``order_items`` para pedidos de productos.
* ``appointments`` para citas de servicios.
* ``rental_bookings`` para rentas y alojamiento.
* ``analytics_events`` para visitas, carrito e inicio de checkout.

No guarda datos personales de navegación: solo un identificador anónimo de
visitante y el negocio relacionado.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.analytics_event import AnalyticsEvent
from app.models.appointment import Appointment
from app.models.business_service import BusinessService
from app.models.lodging_review import LodgingReview
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.rental_booking import RentalBooking
from app.models.restaurant import Restaurant
from app.models.review import Review
from app.models.user import User
from app.models.user_membership import UserMembership
from app.services.restaurant_access import FINANCE_ROLES, have_role, my_restaurants
from app.services.schedule_service import get_timezone, local_today

EVENT_TYPES = {"business_view", "add_to_cart", "checkout_start", "item_view"}
DAY_LABELS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
HOUR_LABELS = [f"{hour:02d}:00" for hour in range(24)]


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _serialize(value):
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, datetime):
        return value.isoformat()
    return value


async def analytics_scope(
    db: AsyncSession,
    current_user: User,
    restaurant_id: str | None,
) -> tuple[list | None, Restaurant | None]:
    """Devuelve los negocios visibles y, si aplica, el negocio filtrado."""
    if current_user.is_superuser:
        if restaurant_id:
            restaurant = await db.get(Restaurant, restaurant_id)
            if not restaurant:
                raise HTTPException(status_code=404, detail="Negocio no encontrado")
            return [restaurant.id], restaurant
        return None, None

    owned = await my_restaurants(db, current_user)
    owned = [
        restaurant
        for restaurant in owned
        if await have_role(db, restaurant.id, current_user, FINANCE_ROLES)
    ]
    if not owned:
        raise HTTPException(status_code=403, detail="No tienes negocios registrados")
    if restaurant_id:
        match = next((r for r in owned if str(r.id) == str(restaurant_id)), None)
        if not match:
            raise HTTPException(status_code=403, detail="No tienes acceso a este negocio")
        return [match.id], match
    return [restaurant.id for restaurant in owned], owned[0] if len(owned) == 1 else None


async def analytics_range(
    db: AsyncSession,
    date_from: date | None,
    date_to: date | None,
) -> tuple[datetime, datetime, date, date, str]:
    today = await local_today(db)
    date_to = date_to or today
    date_from = date_from or (date_to - timedelta(days=29))
    if date_from > date_to:
        raise HTTPException(
            status_code=400,
            detail="La fecha inicial no puede ser mayor a la final",
        )
    tz = await get_timezone(db)
    start = datetime.combine(date_from, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(
        date_to + timedelta(days=1), time.min, tzinfo=tz
    ).astimezone(timezone.utc)
    return start, end, date_from, date_to, tz.key


async def _event_totals(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
) -> dict:
    conditions = ["created_at >= :start", "created_at < :end"]
    params = {"start": start, "end": end}
    if restaurant_ids:
        conditions.append("restaurant_id = ANY(CAST(:restaurant_ids AS uuid[]))")
        params["restaurant_ids"] = [str(rid) for rid in restaurant_ids]
    where = " AND ".join(conditions)
    row = (
        await db.execute(
            text(
                f"""
                SELECT
                  count(*) FILTER (WHERE event_type = 'business_view') AS visits,
                  count(DISTINCT coalesce(visitor_id, user_id::text))
                    FILTER (WHERE event_type = 'business_view') AS unique_visitors,
                  count(*) FILTER (WHERE event_type = 'add_to_cart') AS cart_adds,
                  count(*) FILTER (WHERE event_type = 'checkout_start') AS checkouts,
                  count(*) FILTER (WHERE event_type = 'item_view') AS item_views
                FROM analytics_events
                WHERE {where}
                """
            ),
            params,
        )
    ).mappings().one()
    return {
        "visits": int(row["visits"] or 0),
        "unique_visitors": int(row["unique_visitors"] or 0),
        "cart_adds": int(row["cart_adds"] or 0),
        "checkouts": int(row["checkouts"] or 0),
        "item_views": int(row["item_views"] or 0),
    }


async def _growth_metrics(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
    delivered: list[Order],
) -> dict:
    conditions = ["created_at >= :start", "created_at < :end"]
    params: dict = {"start": start, "end": end}
    if restaurant_ids:
        conditions.append("restaurant_id = ANY(CAST(:restaurant_ids AS uuid[]))")
        params["restaurant_ids"] = [str(rid) for rid in restaurant_ids]
    where = " AND ".join(conditions)
    row = (
        await db.execute(
            text(
                f"""
                SELECT
                  count(*) FILTER (WHERE event_type = 'cart_reminder_sent') AS reminders_sent,
                  count(*) FILTER (WHERE event_type = 'cart_recovered') AS recoveries,
                  count(*) FILTER (
                    WHERE event_type = 'cart_recovered'
                      AND COALESCE(event_data->>'reminded', 'false') = 'true'
                  ) AS reminded_recoveries
                FROM analytics_events
                WHERE {where}
                """
            ),
            params,
        )
    ).mappings().one()
    reminders_sent = int(row["reminders_sent"] or 0)
    recoveries = int(row["recoveries"] or 0)
    reminded_recoveries = int(row["reminded_recoveries"] or 0)
    search_summary = (
        await db.execute(
            text(
                """
                SELECT
                  count(*) AS total,
                  count(*) FILTER (
                    WHERE COALESCE((event_data->>'results')::int, 0) = 0
                  ) AS no_results
                FROM analytics_events
                WHERE event_type = 'search'
                  AND created_at >= :start AND created_at < :end
                """
            ),
            {"start": start, "end": end},
        )
    ).mappings().one()
    zero_rows = (
        await db.execute(
            text(
                """
                SELECT event_data->>'query' AS query, count(*) AS count
                FROM analytics_events
                WHERE event_type = 'search'
                  AND created_at >= :start AND created_at < :end
                  AND COALESCE((event_data->>'results')::int, 0) = 0
                GROUP BY 1
                ORDER BY count DESC
                LIMIT 10
                """
            ),
            {"start": start, "end": end},
        )
    ).mappings().all()
    membership_orders = 0
    membership_savings = Decimal("0.00")
    for order in delivered:
        if order.membership_id:
            membership_orders += 1
            membership_savings += _money(order.membership_discount)
    now = datetime.now(timezone.utc)
    active_memberships = int(
        await db.scalar(
            select(func.count(UserMembership.id)).where(
                UserMembership.status == "active",
                UserMembership.starts_at.is_not(None),
                UserMembership.ends_at.is_not(None),
                UserMembership.starts_at <= now,
                UserMembership.ends_at >= now,
            )
        )
        or 0
    )
    renewals = int(
        await db.scalar(
            select(func.count(UserMembership.id)).where(
                UserMembership.renewal_of_id.is_not(None),
                UserMembership.created_at >= start,
                UserMembership.created_at < end,
            )
        )
        or 0
    )
    recovery_rate = (
        round(reminded_recoveries / reminders_sent * 100, 1)
        if reminders_sent
        else 0.0
    )
    membership_share = (
        round(membership_orders / len(delivered) * 100, 1) if delivered else 0.0
    )
    return {
        "cart_reminders_sent": reminders_sent,
        "cart_recoveries": recoveries,
        "reminded_recoveries": reminded_recoveries,
        "cart_recovery_rate": recovery_rate,
        "membership_orders": membership_orders,
        "membership_share": membership_share,
        "membership_savings": _serialize(membership_savings),
        "active_memberships": active_memberships,
        "membership_renewals": renewals,
        "searches_total": int(search_summary["total"] or 0),
        "searches_no_results": int(search_summary["no_results"] or 0),
        "top_zero_searches": [
            {"query": str(item["query"] or ""), "count": int(item["count"] or 0)}
            for item in zero_rows
            if item["query"]
        ],
    }


async def _events_by_day(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
    tz_key: str,
) -> dict[str, dict]:
    conditions = ["created_at >= :start", "created_at < :end"]
    params = {"start": start, "end": end, "tz": tz_key}
    if restaurant_ids:
        conditions.append("restaurant_id = ANY(CAST(:restaurant_ids AS uuid[]))")
        params["restaurant_ids"] = [str(rid) for rid in restaurant_ids]
    where = " AND ".join(conditions)
    rows = (
        await db.execute(
            text(
                f"""
                SELECT
                  (created_at AT TIME ZONE :tz)::date AS day,
                  count(*) FILTER (WHERE event_type = 'business_view') AS visits,
                  count(DISTINCT coalesce(visitor_id, user_id::text))
                    FILTER (WHERE event_type = 'business_view') AS unique_visitors,
                  count(*) FILTER (WHERE event_type = 'add_to_cart') AS cart_adds,
                  count(*) FILTER (WHERE event_type = 'checkout_start') AS checkouts
                FROM analytics_events
                WHERE {where}
                GROUP BY day
                ORDER BY day
                """
            ),
            params,
        )
    ).mappings().all()
    return {
        str(row["day"]): {
            "visits": int(row["visits"] or 0),
            "unique_visitors": int(row["unique_visitors"] or 0),
            "cart_adds": int(row["cart_adds"] or 0),
            "checkouts": int(row["checkouts"] or 0),
        }
        for row in rows
    }


async def _events_by_business(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
) -> dict[str, dict]:
    stmt = (
        select(
            AnalyticsEvent.restaurant_id,
            func.count(AnalyticsEvent.id)
            .filter(AnalyticsEvent.event_type == "business_view")
            .label("visits"),
            func.count(AnalyticsEvent.id)
            .filter(AnalyticsEvent.event_type == "add_to_cart")
            .label("cart_adds"),
        )
        .where(
            AnalyticsEvent.created_at >= start,
            AnalyticsEvent.created_at < end,
            AnalyticsEvent.restaurant_id.is_not(None),
        )
        .group_by(AnalyticsEvent.restaurant_id)
    )
    if restaurant_ids:
        stmt = stmt.where(AnalyticsEvent.restaurant_id.in_(restaurant_ids))
    return {
        str(row.restaurant_id): {
            "visits": int(row.visits or 0),
            "cart_adds": int(row.cart_adds or 0),
        }
        for row in (await db.execute(stmt)).all()
    }


async def _orders(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
) -> list[Order]:
    stmt = select(Order).where(Order.placed_at >= start, Order.placed_at < end)
    if restaurant_ids:
        stmt = stmt.where(Order.restaurant_id.in_(restaurant_ids))
    return list((await db.execute(stmt.order_by(Order.placed_at.asc()))).scalars().all())


async def _appointments(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
) -> list[Appointment]:
    stmt = select(Appointment).where(
        Appointment.status == "completed",
        Appointment.end_at >= start,
        Appointment.end_at < end,
    )
    if restaurant_ids:
        stmt = stmt.where(Appointment.restaurant_id.in_(restaurant_ids))
    return list(
        (await db.execute(stmt.order_by(Appointment.end_at.asc()))).scalars().all()
    )


async def _bookings(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
    kind: str,
    status: str,
) -> list[RentalBooking]:
    stmt = (
        select(RentalBooking)
        .where(
            RentalBooking.booking_kind == kind,
            RentalBooking.status == status,
            RentalBooking.is_block.is_(False),
            RentalBooking.end_at >= start,
            RentalBooking.end_at < end,
        )
        .options(
            selectinload(RentalBooking.items),
            selectinload(RentalBooking.extras),
        )
    )
    if restaurant_ids:
        stmt = stmt.where(RentalBooking.restaurant_id.in_(restaurant_ids))
    return list(
        (await db.execute(stmt.order_by(RentalBooking.end_at.asc()))).scalars().all()
    )


def _booking_total(booking: RentalBooking) -> Decimal:
    items = sum((_money(item.subtotal) for item in booking.items), Decimal("0.00"))
    extras = sum((_money(extra.subtotal) for extra in booking.extras), Decimal("0.00"))
    return items + extras


def _booking_nights(booking: RentalBooking) -> float:
    minutes = sum(
        (int(item.quantity or 1) * int(item.duration_min or 0) for item in booking.items),
        0,
    )
    return round(minutes / 1440, 1)


async def _product_rows(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
) -> list[dict]:
    stmt = (
        select(
            OrderItem.name,
            func.sum(OrderItem.quantity).label("quantity"),
            func.count(func.distinct(Order.id)).label("orders"),
            func.sum(OrderItem.subtotal).label("revenue"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.status == "delivered",
            Order.placed_at >= start,
            Order.placed_at < end,
        )
        .group_by(OrderItem.name)
        .order_by(func.sum(OrderItem.subtotal).desc())
        .limit(20)
    )
    if restaurant_ids:
        stmt = stmt.where(Order.restaurant_id.in_(restaurant_ids))
    rows = (await db.execute(stmt)).all()
    return [
        {
            "name": row.name,
            "quantity": int(row.quantity or 0),
            "orders": int(row.orders or 0),
            "revenue": _serialize(_money(row.revenue)),
        }
        for row in rows
    ]


async def _service_names(
    db: AsyncSession,
    appointments: list[Appointment],
) -> dict[str, str]:
    ids = {a.service_id for a in appointments if a.service_id}
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(BusinessService.id, BusinessService.name).where(
                BusinessService.id.in_(ids)
            )
        )
    ).all()
    return {str(row.id): row.name for row in rows}


def _service_rows(
    appointments: list[Appointment],
    service_names: dict[str, str],
) -> list[dict]:
    grouped: dict[str, dict] = {}
    for appointment in appointments:
        name = service_names.get(str(appointment.service_id), "Servicio")
        row = grouped.setdefault(
            name,
            {"name": name, "quantity": 0, "bookings": 0, "revenue": Decimal("0.00")},
        )
        row["quantity"] += 1
        row["bookings"] += 1
        row["revenue"] += _money(appointment.price)
    return [
        {
            "name": row["name"],
            "quantity": row["quantity"],
            "bookings": row["bookings"],
            "revenue": _serialize(row["revenue"]),
        }
        for row in sorted(
            grouped.values(), key=lambda item: item["revenue"], reverse=True
        )[:20]
    ]


def _booking_item_rows(
    bookings: list[RentalBooking],
    *,
    include_nights: bool = False,
) -> list[dict]:
    grouped: dict[str, dict] = {}
    for booking in bookings:
        for item in booking.items:
            row = grouped.setdefault(
                item.name,
                {
                    "name": item.name,
                    "quantity": 0,
                    "bookings": 0,
                    "nights": 0.0,
                    "revenue": Decimal("0.00"),
                },
            )
            row["quantity"] += int(item.quantity or 0)
            row["bookings"] += 1
            row["revenue"] += _money(item.subtotal)
            if include_nights:
                row["nights"] += round(
                    (int(item.quantity or 1) * int(item.duration_min or 0)) / 1440,
                    1,
                )
    result = []
    for row in sorted(grouped.values(), key=lambda item: item["revenue"], reverse=True)[:20]:
        payload = {
            "name": row["name"],
            "quantity": row["quantity"],
            "bookings": row["bookings"],
            "revenue": _serialize(row["revenue"]),
        }
        if include_nights:
            payload["nights"] = round(row["nights"], 1)
        result.append(payload)
    return result


async def _customer_history(
    db: AsyncSession,
    end: datetime,
    restaurant_ids: list | None,
) -> list[dict]:
    scope = ""
    params: dict = {"end": end}
    if restaurant_ids:
        scope = "WHERE restaurant_id = ANY(CAST(:restaurant_ids AS uuid[]))"
        params["restaurant_ids"] = [str(rid) for rid in restaurant_ids]
    rows = (
        await db.execute(
            text(
                f"""
                SELECT user_id,
                       min(occurred_at) AS first_order,
                       max(occurred_at) AS last_order,
                       count(*) AS orders
                FROM (
                  SELECT restaurant_id, user_id, placed_at AS occurred_at
                  FROM orders
                  WHERE status = 'delivered' AND placed_at < :end
                  UNION ALL
                  SELECT restaurant_id, client_user_id, start_at
                  FROM appointments
                  WHERE status = 'completed' AND start_at < :end
                  UNION ALL
                  SELECT restaurant_id, client_user_id, start_at
                  FROM rental_bookings
                  WHERE is_block = false
                    AND status IN ('completed', 'checked_out')
                    AND start_at < :end
                ) movements
                {scope}
                AND user_id IS NOT NULL
                GROUP BY user_id
                """
                if scope
                else f"""
                SELECT user_id,
                       min(occurred_at) AS first_order,
                       max(occurred_at) AS last_order,
                       count(*) AS orders
                FROM (
                  SELECT restaurant_id, user_id, placed_at AS occurred_at
                  FROM orders
                  WHERE status = 'delivered' AND placed_at < :end
                  UNION ALL
                  SELECT restaurant_id, client_user_id, start_at
                  FROM appointments
                  WHERE status = 'completed' AND start_at < :end
                  UNION ALL
                  SELECT restaurant_id, client_user_id, start_at
                  FROM rental_bookings
                  WHERE is_block = false
                    AND status IN ('completed', 'checked_out')
                    AND start_at < :end
                ) movements
                WHERE user_id IS NOT NULL
                GROUP BY user_id
                """
            ),
            params,
        )
    ).mappings().all()
    return list(rows)


async def _review_stats(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
) -> dict:
    review_stmt = select(
        func.count(Review.id), func.avg(Review.rating)
    ).where(Review.created_at >= start, Review.created_at < end)
    lodging_stmt = select(
        func.count(LodgingReview.id), func.avg(LodgingReview.rating)
    ).where(LodgingReview.created_at >= start, LodgingReview.created_at < end)
    if restaurant_ids:
        review_stmt = review_stmt.where(Review.restaurant_id.in_(restaurant_ids))
        lodging_stmt = lodging_stmt.where(
            LodgingReview.restaurant_id.in_(restaurant_ids)
        )
    review_count, review_avg = (await db.execute(review_stmt)).one()
    lodging_count, lodging_avg = (await db.execute(lodging_stmt)).one()
    count = int(review_count or 0) + int(lodging_count or 0)
    weighted = 0.0
    if review_avg is not None:
        weighted += float(review_avg) * int(review_count or 0)
    if lodging_avg is not None:
        weighted += float(lodging_avg) * int(lodging_count or 0)
    return {
        "count": count,
        "average": f"{weighted / count:.2f}" if count else "0.00",
    }


async def _business_map(
    db: AsyncSession,
    restaurant_ids: list | None,
) -> dict[str, dict]:
    stmt = select(Restaurant.id, Restaurant.name, Restaurant.business_type)
    if restaurant_ids:
        stmt = stmt.where(Restaurant.id.in_(restaurant_ids))
    return {
        str(row.id): {
            "restaurant_id": str(row.id),
            "name": row.name,
            "business_type": row.business_type or "restaurant",
            "visits": 0,
            "cart_adds": 0,
            "orders": 0,
            "appointments": 0,
            "rentals": 0,
            "lodging": 0,
            "transactions": 0,
            "revenue": Decimal("0.00"),
        }
        for row in (await db.execute(stmt.order_by(Restaurant.name))).all()
    }


async def analytics_summary(
    db: AsyncSession,
    current_user: User,
    date_from: date | None = None,
    date_to: date | None = None,
    restaurant_id: str | None = None,
) -> dict:
    restaurant_ids, single = await analytics_scope(db, current_user, restaurant_id)
    start, end, date_from, date_to, tz_key = await analytics_range(
        db, date_from, date_to
    )
    tz = await get_timezone(db)

    orders = await _orders(db, start, end, restaurant_ids)
    delivered = [order for order in orders if order.status == "delivered"]
    cancelled = [order for order in orders if order.status == "cancelled"]
    appointments = await _appointments(db, start, end, restaurant_ids)
    rentals = await _bookings(
        db, start, end, restaurant_ids, "rental", "completed"
    )
    lodging = await _bookings(
        db, start, end, restaurant_ids, "lodging", "checked_out"
    )
    service_names = await _service_names(db, appointments)

    event_totals = await _event_totals(db, start, end, restaurant_ids)
    events_by_day = await _events_by_day(
        db, start, end, restaurant_ids, tz_key
    )
    events_by_business = await _events_by_business(
        db, start, end, restaurant_ids
    )
    product_rows = await _product_rows(db, start, end, restaurant_ids)
    service_rows = _service_rows(appointments, service_names)
    rental_rows = _booking_item_rows(rentals)
    lodging_rows = _booking_item_rows(lodging, include_nights=True)
    customer_history = await _customer_history(db, end, restaurant_ids)
    review_stats = await _review_stats(db, start, end, restaurant_ids)
    business_rows = await _business_map(db, restaurant_ids)
    growth = await _growth_metrics(
        db, start, end, restaurant_ids, delivered
    )

    daily: dict[str, dict] = {}
    day = date_from
    while day <= date_to:
        key = day.isoformat()
        daily[key] = {
            "date": key,
            "visits": 0,
            "unique_visitors": 0,
            "cart_adds": 0,
            "checkouts": 0,
            "orders": 0,
            "appointments": 0,
            "rentals": 0,
            "lodging": 0,
            "transactions": 0,
            "revenue": Decimal("0.00"),
            "sales": Decimal("0.00"),
        }
        day += timedelta(days=1)
    for key, values in events_by_day.items():
        if key in daily:
            daily[key].update(values)

    by_hour = [
        {"hour": hour, "label": HOUR_LABELS[hour], "orders": 0, "revenue": Decimal("0.00")}
        for hour in range(24)
    ]
    by_weekday = [
        {"weekday": index, "label": DAY_LABELS[index], "orders": 0, "revenue": Decimal("0.00")}
        for index in range(7)
    ]
    customer_orders: dict[str, dict] = {}

    def add_customer(user_id, revenue: Decimal):
        if not user_id:
            return
        entry = customer_orders.setdefault(
            str(user_id), {"transactions": 0, "revenue": Decimal("0.00")}
        )
        entry["transactions"] += 1
        entry["revenue"] += revenue

    def add_day(key: str, field: str, revenue: Decimal):
        if key not in daily:
            return
        daily[key][field] += 1
        daily[key]["transactions"] += 1
        daily[key]["sales"] += revenue

    for order in orders:
        placed = order.placed_at.astimezone(tz) if order.placed_at.tzinfo else order.placed_at
        key = placed.date().isoformat()
        if key in daily:
            daily[key]["orders"] += 1
        if order.status != "delivered":
            continue
        revenue = _money(order.total)
        if key in daily:
            daily[key]["transactions"] += 1
            daily[key]["revenue"] += revenue
            daily[key]["sales"] += revenue
        by_hour[placed.hour]["orders"] += 1
        by_hour[placed.hour]["revenue"] += revenue
        by_weekday[placed.weekday()]["orders"] += 1
        by_weekday[placed.weekday()]["revenue"] += revenue
        add_customer(order.user_id, revenue)
        entry = business_rows.get(str(order.restaurant_id))
        if entry:
            entry["orders"] += 1
            entry["transactions"] += 1
            entry["revenue"] += revenue

    for appointment in appointments:
        completed_at = (
            appointment.end_at.astimezone(tz)
            if appointment.end_at.tzinfo
            else appointment.end_at
        )
        revenue = _money(appointment.price)
        add_day(completed_at.date().isoformat(), "appointments", revenue)
        by_hour[completed_at.hour]["orders"] += 1
        by_hour[completed_at.hour]["revenue"] += revenue
        by_weekday[completed_at.weekday()]["orders"] += 1
        by_weekday[completed_at.weekday()]["revenue"] += revenue
        add_customer(appointment.client_user_id, revenue)
        entry = business_rows.get(str(appointment.restaurant_id))
        if entry:
            entry["appointments"] += 1
            entry["transactions"] += 1
            entry["revenue"] += revenue

    for kind, bookings in (("rentals", rentals), ("lodging", lodging)):
        for booking in bookings:
            completed_at = (
                booking.end_at.astimezone(tz)
                if booking.end_at.tzinfo
                else booking.end_at
            )
            revenue = _booking_total(booking)
            add_day(completed_at.date().isoformat(), kind, revenue)
            by_weekday[completed_at.weekday()]["orders"] += 1
            by_weekday[completed_at.weekday()]["revenue"] += revenue
            add_customer(booking.client_user_id, revenue)
            entry = business_rows.get(str(booking.restaurant_id))
            if entry:
                entry[kind] += 1
                entry["transactions"] += 1
                entry["revenue"] += revenue

    for rid, values in events_by_business.items():
        entry = business_rows.get(rid)
        if entry:
            entry["visits"] = values["visits"]
            entry["cart_adds"] = values["cart_adds"]

    orders_revenue = sum((_money(order.total) for order in delivered), Decimal("0.00"))
    appointments_revenue = sum(
        (_money(appointment.price) for appointment in appointments), Decimal("0.00")
    )
    rentals_revenue = sum(
        (_booking_total(booking) for booking in rentals), Decimal("0.00")
    )
    lodging_revenue = sum(
        (_booking_total(booking) for booking in lodging), Decimal("0.00")
    )
    revenue = orders_revenue + appointments_revenue + rentals_revenue + lodging_revenue
    transactions = (
        len(delivered) + len(appointments) + len(rentals) + len(lodging)
    )
    ticket_avg = revenue / transactions if transactions else Decimal("0.00")

    now_limit = end - timedelta(days=30)
    new_customers = 0
    repeat_customers = 0
    at_risk = 0
    for row in customer_history:
        first_order = row["first_order"]
        last_order = row["last_order"]
        if first_order and first_order >= start:
            new_customers += 1
        if last_order and last_order < now_limit:
            at_risk += 1
    for values in customer_orders.values():
        if values["transactions"] >= 2:
            repeat_customers += 1

    customer_ids = list(customer_orders.keys())
    customer_names: dict[str, str] = {}
    if customer_ids:
        rows = (
            await db.execute(
                select(User.id, User.name, User.email).where(User.id.in_(customer_ids))
            )
        ).all()
        customer_names = {
            str(row.id): (row.name or row.email or "Cliente") for row in rows
        }
    top_customers = [
        {
            "name": customer_names.get(user_id, "Cliente"),
            "orders": values["transactions"],
            "revenue": _serialize(values["revenue"]),
        }
        for user_id, values in sorted(
            customer_orders.items(),
            key=lambda item: item[1]["revenue"],
            reverse=True,
        )[:10]
    ]

    visits = event_totals["visits"]
    conversion = (transactions / visits * 100) if visits else 0.0
    funnel = [
        {
            "stage": "Visitas al negocio",
            "value": visits,
            "percent": 100.0 if visits else 0.0,
        },
        {
            "stage": "Agregaron al carrito",
            "value": event_totals["cart_adds"],
            "percent": (event_totals["cart_adds"] / visits * 100) if visits else 0.0,
        },
        {
            "stage": "Iniciaron checkout",
            "value": event_totals["checkouts"],
            "percent": (event_totals["checkouts"] / visits * 100) if visits else 0.0,
        },
        {
            "stage": "Pedidos y reservas",
            "value": transactions,
            "percent": conversion,
        },
    ]
    for index, row in enumerate(funnel):
        if index == 0:
            row["step_percent"] = 100.0 if row["value"] else 0.0
            continue
        previous = funnel[index - 1]["value"]
        row["step_percent"] = (
            round(row["value"] / previous * 100, 1) if previous else 0.0
        )

    business_list = []
    if current_user.is_superuser and not single:
        business_list = [
            {key: _serialize(value) for key, value in entry.items()}
            for entry in business_rows.values()
            if entry["visits"]
            or entry["cart_adds"]
            or entry["transactions"]
        ]
        business_list.sort(key=lambda row: float(row["revenue"]), reverse=True)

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
            "timezone": tz_key,
        },
        "scope": scope,
        "totals": {
            **event_totals,
            "orders": len(orders),
            "delivered": len(delivered),
            "cancelled": len(cancelled),
            "appointments": len(appointments),
            "rentals": len(rentals),
            "lodging": len(lodging),
            "transactions": transactions,
            "revenue": _serialize(revenue),
            "orders_revenue": _serialize(orders_revenue),
            "appointments_revenue": _serialize(appointments_revenue),
            "rentals_revenue": _serialize(rentals_revenue),
            "lodging_revenue": _serialize(lodging_revenue),
            "ticket_avg": _serialize(ticket_avg),
            "conversion": round(conversion, 1),
            "new_customers": new_customers,
            "repeat_customers": repeat_customers,
            "at_risk_customers": at_risk,
            "reviews": review_stats["count"],
            "rating_avg": review_stats["average"],
        },
        "funnel": funnel,
        "growth": growth,
        "by_day": [
            {key: _serialize(value) for key, value in row.items()}
            for row in daily.values()
        ],
        "top_products": product_rows,
        "top_services": service_rows,
        "top_rentals": rental_rows,
        "top_lodging": lodging_rows,
        "peak_hours": [
            {key: _serialize(value) for key, value in row.items()}
            for row in by_hour
        ],
        "peak_days": [
            {key: _serialize(value) for key, value in row.items()}
            for row in by_weekday
        ],
        "top_customers": top_customers,
        "businesses": business_list,
    }
