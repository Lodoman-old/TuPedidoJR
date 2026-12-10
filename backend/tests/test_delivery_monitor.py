"""Monitor de reparto: disponibilidad y agrupación de pedidos cercanos."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, email: str, name: str) -> str:
    response = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert response.status_code == 201, response.text
    return response.json()["access_token"]


@pytest.fixture
async def monitor_setup(client: AsyncClient, db_session):
    admin_token = await _register(client, "monitor-admin@test.com", "Admin Monitor")
    admin_id = uuid.UUID(decode_access_token(admin_token)["sub"])
    admin = await db_session.get(User, admin_id)
    admin.is_superuser = True

    courier_token = await _register(client, "monitor-courier@test.com", "Repartidor Monitor")
    courier_id = uuid.UUID(decode_access_token(courier_token)["sub"])
    courier = DeliveryPerson(
        user_id=courier_id,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.9,
        total_deliveries=0,
        current_location="SRID=4326;POINT(-100.99 20.64)",
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=admin_id,
        name="Taquería Monitor",
        business_type="restaurant",
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Monitor",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add_all([courier, restaurant])
    await db_session.flush()

    now = datetime.now(timezone.utc)
    orders = []
    for index, (lat, lng) in enumerate(((20.645, -100.995), (20.646, -100.996))):
        order = Order(
            user_id=admin_id,
            restaurant_id=restaurant.id,
            status="ready",
            delivery_mode="platform",
            admin_delivery=False,
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("125.00"),
            delivery_address=f"Calle Cercana {index + 1}",
            delivery_location=f"SRID=4326;POINT({lng} {lat})",
            payment_method="cash",
            payment_status="approved",
            placed_at=now,
            ready_at=now,
            referral_credit_amount=Decimal("0.00"),
            membership_discount=Decimal("0.00"),
        )
        db_session.add(order)
        orders.append(order)
    await db_session.commit()
    return {
        "admin_token": admin_token,
        "courier_token": courier_token,
        "courier": courier,
        "restaurant": restaurant,
        "orders": orders,
    }


async def test_monitor_shows_couriers_waiting_orders_and_groups(
    client, monitor_setup,
):
    data = monitor_setup
    response = await client.get(
        "/api/v1/admin/delivery/monitor",
        headers=_headers(data["admin_token"]),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["couriers"]["available"] >= 1
    assert len(payload["waiting_orders"]) == 2
    assert len(payload["groups"]) == 1
    group = payload["groups"][0]
    assert group["order_count"] == 2
    assert len(group["stops"]) == 4
    assert group["total_km"] >= 0


async def test_admin_can_assign_group_to_courier(client, monitor_setup, db_session):
    data = monitor_setup
    response = await client.post(
        "/api/v1/admin/orders/assign-group",
        headers=_headers(data["admin_token"]),
        json={
            "courier_id": str(data["courier"].id),
            "order_ids": [str(order.id) for order in data["orders"]],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 2

    for order in data["orders"]:
        await db_session.refresh(order)
        assert order.delivery_person_id == data["courier"].id
        assert order.status in ("ready", "preparing")

    monitor = await client.get(
        "/api/v1/admin/delivery/monitor",
        headers=_headers(data["admin_token"]),
    )
    assert monitor.status_code == 200
    assert monitor.json()["waiting_orders"] == []
    courier = next(
        row for row in monitor.json()["couriers"]["rows"]
        if row["id"] == str(data["courier"].id)
    )
    assert courier["active_services"] == 2


async def test_auto_assignment_takes_group_without_admin(
    client, monitor_setup, db_session,
):
    from app.services.delivery_ops_service import process_delivery_ops

    data = monitor_setup
    result = await process_delivery_ops(db_session)
    assert result["auto_groups"]["enabled"] is True
    assert result["auto_groups"]["groups"] >= 1

    for order in data["orders"]:
        await db_session.refresh(order)
        assert order.delivery_person_id == data["courier"].id


async def test_group_assignment_rejects_if_order_was_already_taken(
    client, monitor_setup, db_session,
):
    data = monitor_setup
    first, second = data["orders"]
    first.delivery_person_id = data["courier"].id
    await db_session.commit()

    response = await client.post(
        "/api/v1/admin/orders/assign-group",
        headers=_headers(data["admin_token"]),
        json={
            "courier_id": str(data["courier"].id),
            "order_ids": [str(first.id), str(second.id)],
        },
    )
    assert response.status_code == 400
    await db_session.refresh(second)
    assert second.delivery_person_id is None


async def test_monitor_requires_admin(client, monitor_setup):
    response = await client.get(
        "/api/v1/admin/delivery/monitor",
        headers=_headers(monitor_setup["courier_token"]),
    )
    assert response.status_code == 403
