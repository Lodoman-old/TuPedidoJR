"""Pausa temporal de ventas para negocios."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.core.security import decode_access_token
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.restaurant_user import RestaurantUser
from app.models.user import User
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, db_session, name, email, *, verify=True):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    user_id = uuid.UUID(decode_access_token(token)["sub"])
    if verify:
        user = await db_session.get(User, user_id)
        user.email_verified = True
        await db_session.commit()
    return token, user_id


async def _make_business(db_session, owner_id, name):
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name=name,
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 5 de Mayo 209",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        pickup_enabled=True,
        delivery_radius_m=5000,
        delivery_fee=Decimal("20.00"),
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.flush()
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name=f"Producto {name}",
        price=Decimal("50.00"),
        preparation_time_min=5,
        is_available=True,
    )
    db_session.add(item)
    await db_session.flush()
    return restaurant, item


async def _setup(client, db_session):
    owner_token, owner_id = await _register(
        client, db_session, "Owner Pausa", "owner-pausa@test.com"
    )
    customer_token, customer_id = await _register(
        client, db_session, "Cliente Pausa", "cliente-pausa@test.com"
    )
    first, first_item = await _make_business(db_session, owner_id, "Pausa A")
    second, second_item = await _make_business(db_session, owner_id, "Pausa B")
    await db_session.commit()
    await set_setting(db_session, "MULTI_BUSINESS_ORDERS_ENABLED", "true")

    entry = {
        "day_of_week": 0,
        "open_time": "00:00",
        "close_time": "00:00",
        "is_closed": False,
    }
    entries = [{**entry, "day_of_week": day} for day in range(7)]
    schedule = await client.put(
        f"/api/v1/restaurants/{first.id}/schedule",
        json={"entries": entries},
        headers=_headers(owner_token),
    )
    assert schedule.status_code == 200, schedule.text
    schedule = await client.put(
        f"/api/v1/restaurants/{second.id}/schedule",
        json={"entries": entries},
        headers=_headers(owner_token),
    )
    assert schedule.status_code == 200, schedule.text

    delivered = Order(
        user_id=customer_id,
        restaurant_id=first.id,
        status="delivered",
        subtotal=Decimal("50.00"),
        delivery_fee=Decimal("20.00"),
        total=Decimal("70.00"),
        delivery_address="Calle 5 de Mayo 209",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="paid",
        delivery_mode="platform",
        fulfillment_type="delivery",
        placed_at=datetime.now(timezone.utc) - timedelta(days=1),
        delivered_at=datetime.now(timezone.utc) - timedelta(hours=20),
    )
    db_session.add(delivered)
    await db_session.flush()
    db_session.add(
        OrderItem(
            order_id=delivered.id,
            menu_item_id=first_item.id,
            name=first_item.name,
            quantity=1,
            unit_price=Decimal("50.00"),
            subtotal=Decimal("50.00"),
        )
    )
    await db_session.commit()
    return {
        "owner_token": owner_token,
        "owner_id": owner_id,
        "customer_token": customer_token,
        "customer_id": customer_id,
        "first": first,
        "first_item": first_item,
        "second": second,
        "second_item": second_item,
        "delivered": delivered,
    }


def _order_body(restaurant, item, **extra):
    body = {
        "restaurant_id": str(restaurant.id),
        "items": [
            {
                "menu_item_id": str(item.id),
                "quantity": 1,
                "option_ids": [],
            }
        ],
        "delivery_address": "Calle 5 de Mayo 209",
        "delivery_location": {"lat": 20.6449, "lng": -100.9945},
        "payment_method": "cash",
        "tip_amount": 0,
        "points_to_redeem": 0,
    }
    body.update(extra)
    return body


def _multi_body(first, first_item, second, second_item):
    return {
        "businesses": [
            {
                "restaurant_id": str(first.id),
                "items": [
                    {"menu_item_id": str(first_item.id), "quantity": 1}
                ],
            },
            {
                "restaurant_id": str(second.id),
                "items": [
                    {"menu_item_id": str(second_item.id), "quantity": 1}
                ],
            },
        ],
        "delivery_address": "Calle 5 de Mayo 209",
        "delivery_location": {"lat": 20.6449, "lng": -100.9945},
        "payment_method": "cash",
    }


async def test_pause_blocks_new_orders_and_shows_status(client, db_session):
    data = await _setup(client, db_session)
    first = data["first"]
    owner_token = data["owner_token"]
    customer_token = data["customer_token"]

    paused = await client.post(
        f"/api/v1/restaurants/{first.id}/sales-pause",
        json={"duration_minutes": 60, "reason": "Mucha demanda"},
        headers=_headers(owner_token),
    )
    assert paused.status_code == 200, paused.text
    payload = paused.json()
    assert payload["sales_paused"] is True
    assert payload["sales_paused_until"] is not None
    assert payload["sales_pause_reason"] == "Mucha demanda"
    assert "pausadas temporalmente" in payload["message"].lower()

    status = await client.get(f"/api/v1/restaurants/{first.id}/open-status")
    assert status.status_code == 200
    status_data = status.json()
    assert status_data["is_open_now"] is False
    assert status_data["sales_paused"] is True
    assert status_data["sales_pause_reason"] == "Mucha demanda"
    assert "pausadas temporalmente" in status_data["message"].lower()

    detail = await client.get(f"/api/v1/restaurants/{first.id}")
    assert detail.status_code == 200
    detail_data = detail.json()
    assert detail_data["is_open_now"] is False
    assert detail_data["sales_paused"] is True

    onboarding = await client.get(
        f"/api/v1/restaurants/{first.id}/onboarding",
        headers=_headers(owner_token),
    )
    assert onboarding.status_code == 200, onboarding.text
    assert "pausadas temporalmente" in onboarding.json()["status_message"].lower()

    listing = await client.get(
        "/api/v1/restaurants",
        params={"business_type": "restaurant"},
    )
    assert listing.status_code == 200
    row = next(r for r in listing.json() if r["id"] == str(first.id))
    assert row["sales_paused"] is True
    assert row["is_open_now"] is False

    open_listing = await client.get(
        "/api/v1/restaurants",
        params={"business_type": "restaurant", "open_now": "true"},
    )
    assert open_listing.status_code == 200
    assert all(r["id"] != str(first.id) for r in open_listing.json())

    favorite = await client.post(
        f"/api/v1/profile/favorites/{first.id}",
        headers=_headers(customer_token),
    )
    assert favorite.status_code in (200, 201), favorite.text
    favorites = await client.get(
        "/api/v1/profile/favorites", headers=_headers(customer_token)
    )
    assert favorites.status_code == 200
    fav_row = next(f for f in favorites.json() if f["id"] == str(first.id))
    assert fav_row["sales_paused"] is True
    assert fav_row["is_open_now"] is False

    order = await client.post(
        "/api/v1/orders",
        json=_order_body(first, data["first_item"]),
        headers=_headers(customer_token),
    )
    assert order.status_code == 409
    assert "pausadas temporalmente" in order.json()["detail"].lower()

    scheduled = await client.post(
        "/api/v1/orders",
        json=_order_body(
            first,
            data["first_item"],
            scheduled_for=(
                datetime.now(timezone.utc) + timedelta(hours=2)
            ).isoformat(),
        ),
        headers=_headers(customer_token),
    )
    assert scheduled.status_code == 409
    assert "pausadas temporalmente" in scheduled.json()["detail"].lower()

    multi = await client.post(
        "/api/v1/multi-orders",
        json=_multi_body(
            first,
            data["first_item"],
            data["second"],
            data["second_item"],
        ),
        headers=_headers(customer_token),
    )
    assert multi.status_code == 409
    assert "Pausa A" in multi.json()["detail"]
    assert "pausadas temporalmente" in multi.json()["detail"].lower()

    reorder = await client.post(
        f"/api/v1/orders/{data['delivered'].id}/reorder",
        headers=_headers(customer_token),
    )
    assert reorder.status_code == 400
    assert "pausadas temporalmente" in reorder.json()["detail"].lower()


async def test_auto_resume_after_time_and_manual_resume(client, db_session):
    data = await _setup(client, db_session)
    first = data["first"]
    owner_token = data["owner_token"]
    customer_token = data["customer_token"]

    await set_setting(db_session, "DELIVERY_FREE_RADIUS_KM", "0")
    paused = await client.post(
        f"/api/v1/restaurants/{first.id}/sales-pause",
        json={"duration_minutes": 30},
        headers=_headers(owner_token),
    )
    assert paused.status_code == 200

    # Simula que ya pasó la hora de reactivación.
    restaurant = await db_session.get(Restaurant, first.id)
    restaurant.sales_paused_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db_session.commit()

    status = await client.get(f"/api/v1/restaurants/{first.id}/open-status")
    assert status.status_code == 200
    status_data = status.json()
    assert status_data["sales_paused"] is False
    assert status_data["sales_paused_until"] is None
    assert status_data["is_open_now"] is True

    order = await client.post(
        "/api/v1/orders",
        json=_order_body(first, data["first_item"]),
        headers=_headers(customer_token),
    )
    assert order.status_code == 201, order.text

    # Pausa manual sin fecha límite.
    manual = await client.post(
        f"/api/v1/restaurants/{first.id}/sales-pause",
        json={"duration_minutes": None, "reason": "Sin ingredientes"},
        headers=_headers(owner_token),
    )
    assert manual.status_code == 200
    manual_data = manual.json()
    assert manual_data["sales_paused"] is True
    assert manual_data["sales_paused_until"] is None

    resumed = await client.post(
        f"/api/v1/restaurants/{first.id}/sales-resume",
        json={},
        headers=_headers(owner_token),
    )
    assert resumed.status_code == 200
    assert resumed.json()["sales_paused"] is False

    order_after = await client.post(
        "/api/v1/orders",
        json=_order_body(first, data["first_item"]),
        headers=_headers(customer_token),
    )
    assert order_after.status_code == 201, order_after.text


async def test_only_managers_can_pause_or_resume(client, db_session):
    data = await _setup(client, db_session)
    first = data["first"]
    owner_token = data["owner_token"]
    customer_token = data["customer_token"]

    staff_token, staff_id = await _register(
        client, db_session, "Staff Pausa", "staff-pausa@test.com"
    )
    manager_token, manager_id = await _register(
        client, db_session, "Manager Pausa", "manager-pausa@test.com"
    )
    db_session.add_all([
        RestaurantUser(
            restaurant_id=first.id,
            user_id=staff_id,
            role="staff",
            is_active=True,
        ),
        RestaurantUser(
            restaurant_id=first.id,
            user_id=manager_id,
            role="manager",
            is_active=True,
        ),
    ])
    await db_session.commit()

    body = {"duration_minutes": 30}
    for token in (customer_token, staff_token):
        denied = await client.post(
            f"/api/v1/restaurants/{first.id}/sales-pause",
            json=body,
            headers=_headers(token),
        )
        assert denied.status_code == 403

    allowed = await client.post(
        f"/api/v1/restaurants/{first.id}/sales-pause",
        json=body,
        headers=_headers(manager_token),
    )
    assert allowed.status_code == 200
    assert allowed.json()["sales_paused"] is True

    staff_resume = await client.post(
        f"/api/v1/restaurants/{first.id}/sales-resume",
        json={},
        headers=_headers(staff_token),
    )
    assert staff_resume.status_code == 403

    resumed = await client.post(
        f"/api/v1/restaurants/{first.id}/sales-resume",
        json={},
        headers=_headers(owner_token),
    )
    assert resumed.status_code == 200
    assert resumed.json()["sales_paused"] is False


def test_pause_state_messages_and_expiration():
    from zoneinfo import ZoneInfo

    from app.services.schedule_service import sales_pause_state_from_values

    tz = ZoneInfo("America/Mexico_City")
    now = datetime(2026, 12, 22, 14, 0, tzinfo=tz)
    until = datetime(2026, 12, 22, 15, 30, tzinfo=tz)

    active = sales_pause_state_from_values(
        now, until, "Mucha demanda", now, tz
    )
    assert active["sales_paused"] is True
    assert "hoy a las 15:30" in active["message"]

    indefinite = sales_pause_state_from_values(now, None, None, now, tz)
    assert indefinite["sales_paused"] is True
    assert indefinite["sales_paused_until"] is None
    assert "Vuelve pronto" in indefinite["message"]

    expired = sales_pause_state_from_values(
        now, now - timedelta(minutes=1), None, now, tz
    )
    assert expired["sales_paused"] is False
    assert expired["message"] == ""
