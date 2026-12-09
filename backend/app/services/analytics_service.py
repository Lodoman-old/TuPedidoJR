"""Analítica de negocio: embudo, productos, horarios y clientes.

La analítica se apoya en dos fuentes:

* ``orders`` y ``order_items`` para ventas reales.
* ``analytics_events`` para visitas al negocio, productos agregados al
  carrito e inicios de checkout.

No guarda datos personales de navegación: solo un identificador anónimo de
visitante y el negocio relacionado.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.analytics_event import AnalyticsEvent
from app.models.lodging_review import LodgingReview
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.review import Review
from app.models.user import User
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


async def _customer_history(
    db: AsyncSession,
    end: datetime,
    restaurant_ids: list | None,
) -> list[dict]:
    stmt = (
        select(
            Order.user_id,
            func.min(Order.placed_at).label("first_order"),
            func.max(Order.placed_at).label("last_order"),
            func.count(Order.id).label("orders"),
        )
        .where(Order.status == "delivered", Order.placed_at < end)
        .group_by(Order.user_id)
    )
    if restaurant_ids:
        stmt = stmt.where(Order.restaurant_id.in_(restaurant_ids))
    return list((await db.execute(stmt)).mappings().all())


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


async def _business_comparison(
    db: AsyncSession,
    start: datetime,
    end: datetime,
    restaurant_ids: list | None,
) -> list[dict]:
    business_stmt = select(Restaurant.id, Restaurant.name, Restaurant.business_type)
    if restaurant_ids:
        business_stmt = business_stmt.where(Restaurant.id.in_(restaurant_ids))
    businesses = {
        str(row.id): {
            "restaurant_id": str(row.id),
            "name": row.name,
            "business_type": row.business_type or "restaurant",
            "visits": 0,
            "cart_adds": 0,
            "orders": 0,
            "revenue": Decimal("0.00"),
        }
        for row in (await db.execute(business_stmt.order_by(Restaurant.name))).all()
    }

    order_stmt = (
        select(
            Order.restaurant_id,
            func.count(Order.id).label("orders"),
            func.sum(Order.total).label("revenue"),
        )
        .where(
            Order.status == "delivered",
            Order.placed_at >= start,
            Order.placed_at < end,
        )
        .group_by(Order.restaurant_id)
    )
    if restaurant_ids:
        order_stmt = order_stmt.where(Order.restaurant_id.in_(restaurant_ids))
    for row in (await db.execute(order_stmt)).all():
        entry = businesses.get(str(row.restaurant_id))
        if entry:
            entry["orders"] = int(row.orders or 0)
            entry["revenue"] = _money(row.revenue)

    event_stmt = (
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
        event_stmt = event_stmt.where(
            AnalyticsEvent.restaurant_id.in_(restaurant_ids)
        )
    for row in (await db.execute(event_stmt)).all():
        entry = businesses.get(str(row.restaurant_id))
        if entry:
            entry["visits"] = int(row.visits or 0)
            entry["cart_adds"] = int(row.cart_adds or 0)

    rows = [
        {key: _serialize(value) for key, value in entry.items()}
        for entry in businesses.values()
        if entry["visits"] or entry["cart_adds"] or entry["orders"]
    ]
    return sorted(rows, key=lambda row: float(row["revenue"]), reverse=True)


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
    event_totals = await _event_totals(db, start, end, restaurant_ids)
    events_by_day = await _events_by_day(
        db, start, end, restaurant_ids, tz_key
    )
    product_rows = await _product_rows(db, start, end, restaurant_ids)
    customer_history = await _customer_history(db, end, restaurant_ids)
    review_stats = await _review_stats(db, start, end, restaurant_ids)
    business_rows = await _business_comparison(db, start, end, restaurant_ids)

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
            "delivered": 0,
            "revenue": Decimal("0.00"),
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

    for order in orders:
        placed = order.placed_at.astimezone(tz) if order.placed_at.tzinfo else order.placed_at
        key = placed.date().isoformat()
        if key in daily:
            daily[key]["orders"] += 1
            if order.status == "delivered":
                daily[key]["delivered"] += 1
        if order.status == "delivered":
            revenue = _money(order.total)
            by_hour[placed.hour]["orders"] += 1
            by_hour[placed.hour]["revenue"] += revenue
            by_weekday[placed.weekday()]["orders"] += 1
            by_weekday[placed.weekday()]["revenue"] += revenue
            entry = customer_orders.setdefault(
                str(order.user_id),
                {"orders": 0, "revenue": Decimal("0.00")},
            )
            entry["orders"] += 1
            entry["revenue"] += revenue

    revenue = sum((_money(order.total) for order in delivered), Decimal("0.00"))
    ticket_avg = revenue / len(delivered) if delivered else Decimal("0.00")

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
        if values["orders"] >= 2:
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
            "orders": values["orders"],
            "revenue": _serialize(values["revenue"]),
        }
        for user_id, values in sorted(
            customer_orders.items(),
            key=lambda item: item[1]["revenue"],
            reverse=True,
        )[:10]
    ]

    visits = event_totals["visits"]
    orders_count = len(orders)
    delivered_count = len(delivered)
    conversion = (delivered_count / visits * 100) if visits else 0.0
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
            "stage": "Pedidos entregados",
            "value": delivered_count,
            "percent": conversion,
        },
    ]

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
            "orders": orders_count,
            "delivered": len(delivered),
            "cancelled": len(cancelled),
            "revenue": _serialize(revenue),
            "ticket_avg": _serialize(ticket_avg),
            "conversion": round(conversion, 1),
            "new_customers": new_customers,
            "repeat_customers": repeat_customers,
            "at_risk_customers": at_risk,
            "reviews": review_stats["count"],
            "rating_avg": review_stats["average"],
        },
        "funnel": funnel,
        "by_day": [
            {key: _serialize(value) for key, value in row.items()}
            for row in daily.values()
        ],
        "top_products": product_rows,
        "peak_hours": [
            {key: _serialize(value) for key, value in row.items()}
            for row in by_hour
        ],
        "peak_days": [
            {key: _serialize(value) for key, value in row.items()}
            for row in by_weekday
        ],
        "top_customers": top_customers,
        "businesses": business_rows if current_user.is_superuser and not single else [],
    }
