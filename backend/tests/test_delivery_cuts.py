"""Cortes de reparto por repartidor y periodo."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.core.security import decode_access_token
from app.models.delivery_payout import DeliveryPayout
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
async def cuts_setup(client: AsyncClient, db_session):
    admin_token = await _register(client, "cuts-admin@test.com", "Admin Cortes")
    admin_id = uuid.UUID(decode_access_token(admin_token)["sub"])
    admin = await db_session.get(User, admin_id)
    admin.is_superuser = True

    courier_token = await _register(client, "cuts-courier@test.com", "Repartidor Cortes")
    courier_user_id = uuid.UUID(decode_access_token(courier_token)["sub"])
    courier = DeliveryPerson(
        user_id=courier_user_id,
        vehicle_type="motorcycle",
        is_available=True,
        payout_method="cash",
        payout_frequency_days=7,
        total_deliveries=1,
        pending_platform_debt=Decimal("0.00"),
        pending_platform_credit=Decimal("0.00"),
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=admin_id,
        name="Taquería Cortes",
        business_type="restaurant",
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Cortes",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add_all([courier, restaurant])
    await db_session.flush()

    now = datetime.now(timezone.utc)
    order = Order(
        user_id=admin_id,
        restaurant_id=restaurant.id,
        delivery_person_id=courier.id,
        status="delivered",
        delivery_mode="platform",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("125.00"),
        tip_amount=Decimal("10.00"),
        delivery_earnings=Decimal("35.00"),
        delivery_address="Calle Cortes",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="approved",
        placed_at=now - timedelta(hours=1),
        delivered_at=now,
        referral_credit_amount=Decimal("0.00"),
        membership_discount=Decimal("0.00"),
    )
    db_session.add(order)
    await db_session.flush()
    cut = DeliveryPayout(
        delivery_person_id=courier.id,
        period_start=date.today(),
        period_end=date.today(),
        orders_count=1,
        total_earnings=Decimal("35.00"),
        total_debt=Decimal("90.00"),
        total_advances=Decimal("0.00"),
        net_amount=Decimal("-55.00"),
        direction="to_platform",
        payout_method="cash",
        confirmation_code="123456",
        status="pending",
    )
    db_session.add(cut)
    await db_session.commit()
    return {
        "admin_token": admin_token,
        "courier_token": courier_token,
        "courier": courier,
        "order": order,
        "cut": cut,
    }


async def test_delivery_cuts_summary_by_courier_and_period(client, cuts_setup):
    data = cuts_setup
    response = await client.get(
        "/api/v1/admin/delivery/cuts",
        headers=_headers(data["admin_token"]),
        params={
            "date_from": (date.today() - timedelta(days=1)).isoformat(),
            "date_to": date.today().isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["period"]["date_from"]
    assert payload["totals"]["orders"] == 1
    assert payload["totals"]["cash_collected"] == "125.00"
    assert payload["totals"]["earnings"] == "35.00"
    assert payload["totals"]["tips"] == "10.00"
    assert payload["totals"]["debt_generated"] == "90.00"
    assert payload["totals"]["cuts"] == 1
    assert payload["totals"]["cuts_net"] == "-55.00"

    courier = next(
        row for row in payload["couriers"]
        if row["id"] == str(data["courier"].id)
    )
    assert courier["period"]["orders"] == 1
    assert courier["period"]["cash_collected"] == "125.00"
    assert len(courier["cuts"]) == 1
    assert courier["cuts"][0]["confirmation_code"] == "123456"


async def test_admin_can_mark_courier_cut_paid(client, cuts_setup, db_session):
    data = cuts_setup
    response = await client.post(
        f"/api/v1/admin/payouts/courier/{data['cut'].id}/mark-paid",
        headers=_headers(data["admin_token"]),
        json={"confirmation_code": "123456", "method": "cash"},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(data["cut"])
    assert data["cut"].status == "paid"
    assert data["cut"].paid_at is not None


async def test_delivery_cuts_requires_admin(client, cuts_setup):
    response = await client.get(
        "/api/v1/admin/delivery/cuts",
        headers=_headers(cuts_setup["courier_token"]),
    )
    assert response.status_code == 403
