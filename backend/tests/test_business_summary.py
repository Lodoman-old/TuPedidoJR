"""Resumen semanal del negocio: comparativa, cancelaciones y push."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.core.security import decode_access_token
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services import business_summary_service
from app.services.order_service import get_setting_value
from app.services.setting_service import set_setting


async def _register(client, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    return uuid.UUID(decode_access_token(token)["sub"])


def _order(
    restaurant_id,
    user_id,
    *,
    status="delivered",
    delivered_at=None,
    cancelled_at=None,
    subtotal="100.00",
    commission="15.00",
    platform_fee="2.00",
):
    placed = (delivered_at or cancelled_at or datetime.now(timezone.utc))
    return Order(
        user_id=user_id,
        restaurant_id=restaurant_id,
        status=status,
        subtotal=Decimal(subtotal),
        delivery_fee=Decimal("25.00"),
        total=Decimal(subtotal) + Decimal("25.00"),
        delivery_address="Calle 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="paid" if status == "delivered" else "pending",
        delivery_mode="platform",
        fulfillment_type="delivery",
        platform_commission=Decimal(commission),
        flat_usage_fee=Decimal(platform_fee),
        placed_at=placed,
        delivered_at=delivered_at,
        cancelled_at=cancelled_at,
    )


async def _setup(client, db_session):
    owner_id = await _register(client, "Dueño Resumen", "owner-resumen@test.com")
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Resto Resumen",
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.commit()
    return owner_id, restaurant


async def test_weekly_summary_compares_previous_week_and_sends_push(
    client, db_session, session_factory, monkeypatch
):
    owner_id, restaurant = await _setup(client, db_session)
    mock_now = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
    current_1 = _order(
        restaurant.id,
        owner_id,
        delivered_at=datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc),
        subtotal="100.00",
        commission="15.00",
        platform_fee="2.00",
    )
    current_2 = _order(
        restaurant.id,
        owner_id,
        delivered_at=datetime(2026, 1, 4, 15, 0, tzinfo=timezone.utc),
        subtotal="50.00",
        commission="7.50",
        platform_fee="1.00",
    )
    previous = _order(
        restaurant.id,
        owner_id,
        delivered_at=datetime(2025, 12, 26, 15, 0, tzinfo=timezone.utc),
        subtotal="100.00",
        commission="15.00",
        platform_fee="2.00",
    )
    cancelled = _order(
        restaurant.id,
        owner_id,
        status="cancelled",
        cancelled_at=datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc),
    )
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Café especial",
        price=Decimal("50.00"),
        preparation_time_min=5,
        is_available=True,
    )
    db_session.add(item)
    await db_session.flush()
    db_session.add_all([current_1, current_2, previous, cancelled])
    await db_session.flush()
    db_session.add(
        OrderItem(
            order_id=current_1.id,
            menu_item_id=item.id,
            name="Café especial",
            quantity=2,
            unit_price=Decimal("50.00"),
            subtotal=Decimal("100.00"),
        )
    )
    await db_session.commit()

    async def fake_now(db):
        return mock_now

    monkeypatch.setattr(business_summary_service, "async_session", session_factory)
    monkeypatch.setattr(business_summary_service, "local_now", fake_now)
    emails = []
    pushes = []

    async def fake_email(db, email, subject, html):
        emails.append({"email": email, "subject": subject, "html": html})

    async def fake_push(db, user_id, title, body, data=None, style=None):
        pushes.append({
            "user_id": user_id,
            "title": title,
            "body": body,
            "data": data or {},
            "style": style,
        })
        return {"sent": 1}

    monkeypatch.setattr(business_summary_service, "send_email", fake_email)
    monkeypatch.setattr(business_summary_service, "send_to_user", fake_push)

    await business_summary_service.maybe_send_weekly_business_summary()

    assert len(emails) == 1
    assert emails[0]["email"] == "owner-resumen@test.com"
    html = emails[0]["html"]
    assert "Cancelaciones" in html
    assert "vs. semana anterior" in html
    assert "+50%" in html or "50%" in html
    assert "Café especial" in html

    assert len(pushes) == 1
    assert pushes[0]["user_id"] == owner_id
    assert pushes[0]["title"] == "Tu resumen semanal"
    assert "2 pedido(s)" in pushes[0]["body"]
    assert "cancelaciones 1" in pushes[0]["body"]
    assert pushes[0]["data"]["type"] == "business_summary"
    assert pushes[0]["data"]["url"] == f"/web/restaurants/{restaurant.id}/earnings"

    stored = await get_setting_value(
        db_session, "BUSINESS_SUMMARY_LAST_DATE", ""
    )
    assert stored == "2026-01-05"

    emails.clear()
    pushes.clear()
    await business_summary_service.maybe_send_weekly_business_summary()
    assert emails == []
    assert pushes == []


async def test_weekly_summary_push_can_be_disabled(
    client, db_session, session_factory, monkeypatch
):
    owner_id, restaurant = await _setup(client, db_session)
    await set_setting(db_session, "BUSINESS_SUMMARY_PUSH_ENABLED", "false")
    await db_session.commit()
    mock_now = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
    current = _order(
        restaurant.id,
        owner_id,
        delivered_at=datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc),
    )
    db_session.add(current)
    await db_session.commit()

    async def fake_now(db):
        return mock_now

    monkeypatch.setattr(business_summary_service, "async_session", session_factory)
    monkeypatch.setattr(business_summary_service, "local_now", fake_now)
    emails = []
    pushes = []

    async def fake_email(db, email, subject, html):
        emails.append(email)

    async def fake_push(*args, **kwargs):
        pushes.append(args)

    monkeypatch.setattr(business_summary_service, "send_email", fake_email)
    monkeypatch.setattr(business_summary_service, "send_to_user", fake_push)
    await business_summary_service.maybe_send_weekly_business_summary()
    assert emails == ["owner-resumen@test.com"]
    assert pushes == []
