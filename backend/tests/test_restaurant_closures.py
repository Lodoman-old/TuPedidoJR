"""Días de cierre y vacaciones programadas de los negocios."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.core.security import decode_access_token
from app.models.menu_item import MenuItem
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.schedule_service import (
    local_today,
    open_state_map,
    restaurant_open_state,
    schedule_state_at,
)


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, db_session, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    user_id = uuid.UUID(decode_access_token(token)["sub"])
    user = await db_session.get(User, user_id)
    user.email_verified = True
    await db_session.commit()
    return token, user_id


async def _setup(client, db_session):
    owner_token, owner_id = await _register(
        client, db_session, "Dueño Cierres", "owner-cierres@test.com"
    )
    customer_token, _customer_id = await _register(
        client, db_session, "Cliente Cierres", "cliente-cierres@test.com"
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Café Cierres",
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        pickup_enabled=True,
        delivery_radius_m=5000,
        delivery_fee=Decimal("20.00"),
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Café",
        price=Decimal("40.00"),
        preparation_time_min=5,
        is_available=True,
    )
    db_session.add_all([restaurant, item])
    await db_session.commit()
    entries = [
        {
            "day_of_week": day,
            "open_time": "00:00",
            "close_time": "00:00",
            "is_closed": False,
        }
        for day in range(7)
    ]
    schedule = await client.put(
        f"/api/v1/restaurants/{restaurant.id}/schedule",
        json={"entries": entries},
        headers=_headers(owner_token),
    )
    assert schedule.status_code == 200, schedule.text
    return {
        "owner_token": owner_token,
        "customer_token": customer_token,
        "restaurant": restaurant,
        "item": item,
    }


def _order_body(restaurant, item):
    return {
        "restaurant_id": str(restaurant.id),
        "items": [{"menu_item_id": str(item.id), "quantity": 1}],
        "delivery_address": "Calle 1",
        "delivery_location": {"lat": 20.6449, "lng": -100.9945},
        "payment_method": "cash",
    }


async def test_closure_crud_and_validation(client, db_session):
    data = await _setup(client, db_session)
    restaurant = data["restaurant"]
    owner_token = data["owner_token"]
    customer_token = data["customer_token"]
    today = await local_today(db_session)

    denied = await client.post(
        f"/api/v1/restaurants/{restaurant.id}/closures",
        json={
            "start_date": today.isoformat(),
            "end_date": today.isoformat(),
            "reason": "Vacaciones",
        },
        headers=_headers(customer_token),
    )
    assert denied.status_code == 403

    invalid = await client.post(
        f"/api/v1/restaurants/{restaurant.id}/closures",
        json={
            "start_date": (today + timedelta(days=2)).isoformat(),
            "end_date": today.isoformat(),
        },
        headers=_headers(owner_token),
    )
    assert invalid.status_code == 400

    past = await client.post(
        f"/api/v1/restaurants/{restaurant.id}/closures",
        json={
            "start_date": (today - timedelta(days=5)).isoformat(),
            "end_date": (today - timedelta(days=2)).isoformat(),
        },
        headers=_headers(owner_token),
    )
    assert past.status_code == 400

    created = await client.post(
        f"/api/v1/restaurants/{restaurant.id}/closures",
        json={
            "start_date": today.isoformat(),
            "end_date": (today + timedelta(days=2)).isoformat(),
            "reason": "Vacaciones",
        },
        headers=_headers(owner_token),
    )
    assert created.status_code == 201, created.text
    closure_id = created.json()["id"]
    assert created.json()["reason"] == "Vacaciones"

    listing = await client.get(
        f"/api/v1/restaurants/{restaurant.id}/closures",
        headers=_headers(owner_token),
    )
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [closure_id]

    removed = await client.delete(
        f"/api/v1/restaurants/{restaurant.id}/closures/{closure_id}",
        headers=_headers(owner_token),
    )
    assert removed.status_code == 204
    listing = await client.get(
        f"/api/v1/restaurants/{restaurant.id}/closures",
        headers=_headers(owner_token),
    )
    assert listing.json() == []


async def test_closure_marks_business_closed_and_blocks_orders(
    client, db_session
):
    data = await _setup(client, db_session)
    restaurant = data["restaurant"]
    owner_token = data["owner_token"]
    customer_token = data["customer_token"]
    today = await local_today(db_session)
    end = today + timedelta(days=2)

    created = await client.post(
        f"/api/v1/restaurants/{restaurant.id}/closures",
        json={
            "start_date": today.isoformat(),
            "end_date": end.isoformat(),
            "reason": "Vacaciones",
        },
        headers=_headers(owner_token),
    )
    assert created.status_code == 201, created.text

    state = await restaurant_open_state(db_session, restaurant)
    assert state["is_open_now"] is False
    assert state["closure_active"] is True
    assert "Cerrado por Vacaciones" in state["message"]
    assert end.strftime("%d/%m") in state["message"]

    states = await open_state_map(db_session, [restaurant.id])
    assert states[restaurant.id]["is_open_now"] is False
    assert states[restaurant.id]["closure_active"] is True

    scheduled_state = await schedule_state_at(
        db_session, restaurant, datetime.now(timezone.utc)
    )
    assert scheduled_state["is_open"] is False
    assert "Cerrado por Vacaciones" in scheduled_state["message"]

    status = await client.get(f"/api/v1/restaurants/{restaurant.id}/open-status")
    assert status.status_code == 200
    assert status.json()["is_open_now"] is False
    assert status.json()["closure_active"] is True
    assert "Cerrado por Vacaciones" in status.json()["message"]

    detail = await client.get(f"/api/v1/restaurants/{restaurant.id}")
    assert detail.status_code == 200
    assert detail.json()["is_open_now"] is False
    assert "Cerrado por Vacaciones" in detail.json()["open_message"]

    blocked = await client.post(
        "/api/v1/orders",
        json=_order_body(restaurant, data["item"]),
        headers=_headers(customer_token),
    )
    assert blocked.status_code == 409
    assert "Cerrado por Vacaciones" in blocked.json()["detail"]

    closure_id = created.json()["id"]
    removed = await client.delete(
        f"/api/v1/restaurants/{restaurant.id}/closures/{closure_id}",
        headers=_headers(owner_token),
    )
    assert removed.status_code == 204
    state_after = await restaurant_open_state(db_session, restaurant)
    assert state_after["is_open_now"] is True
    assert not state_after.get("closure_active")

    created_order = await client.post(
        "/api/v1/orders",
        json=_order_body(restaurant, data["item"]),
        headers=_headers(customer_token),
    )
    assert created_order.status_code == 201, created_order.text
