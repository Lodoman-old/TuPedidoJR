"""Métricas de reparto: tiempos, tardías y rendimiento."""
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
async def metrics_setup(client: AsyncClient, db_session):
    admin_token = await _register(client, "metrics-admin@test.com", "Admin Métricas")
    admin_id = uuid.UUID(decode_access_token(admin_token)["sub"])
    admin = await db_session.get(User, admin_id)
    admin.is_superuser = True

    courier_token = await _register(client, "metrics-courier@test.com", "Repartidor Métricas")
    courier_user_id = uuid.UUID(decode_access_token(courier_token)["sub"])
    courier = DeliveryPerson(
        user_id=courier_user_id,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.8,
        total_deliveries=2,
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=admin_id,
        name="Taquería Métricas",
        business_type="restaurant",
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Métricas",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add_all([courier, restaurant])
    await db_session.flush()

    base = datetime.now(timezone.utc) - timedelta(hours=3)
    orders = []
    for index, (pickup_delay, route_delay, total, earnings) in enumerate(
        ((10, 20, "125.00", "35.00"), (20, 70, "150.00", "40.00"))
    ):
        placed = base + timedelta(minutes=index * 30)
        ready = placed + timedelta(minutes=5)
        picked = ready + timedelta(minutes=pickup_delay)
        delivered = picked + timedelta(minutes=route_delay)
        order = Order(
            user_id=admin_id,
            restaurant_id=restaurant.id,
            delivery_person_id=courier.id,
            status="delivered",
            delivery_mode="platform",
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal(total),
            delivery_earnings=Decimal(earnings),
            delivery_address="Calle Métricas",
            delivery_location="SRID=4326;POINT(-100.99 20.64)",
            payment_method="cash",
            payment_status="approved",
            placed_at=placed,
            confirmed_at=placed + timedelta(minutes=2),
            awaiting_courier_at=ready,
            ready_at=ready,
            picked_up_at=picked,
            delivered_at=delivered,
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
        "orders": orders,
    }


async def test_delivery_metrics_summary(client, metrics_setup):
    data = metrics_setup
    response = await client.get(
        "/api/v1/admin/delivery/metrics",
        headers=_headers(data["admin_token"]),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["totals"]["deliveries"] == 2
    assert payload["totals"]["late"] == 1
    assert payload["totals"]["on_time_rate"] == 50.0
    assert payload["totals"]["avg_pickup_minutes"] == 15.0
    assert payload["totals"]["avg_delivery_minutes"] == 45.0
    assert payload["totals"]["avg_total_minutes"] == 65.0
    assert payload["totals"]["cash_collected"] == "275.00"
    assert payload["totals"]["earnings"] == "75.00"

    courier = next(
        row for row in payload["couriers"]
        if row["id"] == str(data["courier"].id)
    )
    assert courier["deliveries"] == 2
    assert courier["late"] == 1
    assert courier["on_time_rate"] == 50.0
    assert len(payload["slowest"]) == 2
    assert payload["slowest"][0]["total_minutes"] == 95.0


async def test_delivery_metrics_requires_admin(client, metrics_setup):
    response = await client.get(
        "/api/v1/admin/delivery/metrics",
        headers=_headers(metrics_setup["courier_token"]),
    )
    assert response.status_code == 403
