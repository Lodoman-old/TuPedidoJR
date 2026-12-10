"""Analítica de retención de clientes."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.core.security import decode_access_token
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
async def retention_setup(client: AsyncClient, db_session):
    admin_token = await _register(client, "retention-admin@test.com", "Admin Retención")
    admin_id = uuid.UUID(decode_access_token(admin_token)["sub"])
    admin = await db_session.get(User, admin_id)
    admin.is_superuser = True

    customer_a = uuid.UUID(decode_access_token(await _register(client, "ret-a@test.com", "Cliente A"))["sub"])
    customer_b = uuid.UUID(decode_access_token(await _register(client, "ret-b@test.com", "Cliente B"))["sub"])
    customer_c = uuid.UUID(decode_access_token(await _register(client, "ret-c@test.com", "Cliente C"))["sub"])
    customer_d = uuid.UUID(decode_access_token(await _register(client, "ret-d@test.com", "Cliente D"))["sub"])

    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=admin_id,
        name="Taquería Retención",
        business_type="restaurant",
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Retención",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.flush()

    now = datetime.now(timezone.utc)

    def add_order(customer_id, days_ago, total):
        delivered = now - timedelta(days=days_ago)
        db_session.add(
            Order(
                user_id=customer_id,
                restaurant_id=restaurant.id,
                status="delivered",
                delivery_mode="platform",
                subtotal=Decimal(str(total)),
                delivery_fee=Decimal("0.00"),
                total=Decimal(str(total)),
                delivery_earnings=Decimal("0.00"),
                delivery_address="Calle Retención",
                delivery_location="SRID=4326;POINT(-100.99 20.64)",
                payment_method="cash",
                payment_status="approved",
                placed_at=delivered - timedelta(hours=1),
                delivered_at=delivered,
                referral_credit_amount=Decimal("0.00"),
                membership_discount=Decimal("0.00"),
            )
        )

    add_order(customer_a, 120, "300.00")
    add_order(customer_a, 5, "100.00")
    add_order(customer_a, 3, "150.00")
    add_order(customer_b, 7, "200.00")
    add_order(customer_c, 40, "80.00")
    add_order(customer_d, 200, "50.00")
    await db_session.commit()
    return {"admin_token": admin_token}


async def test_retention_report_totals_and_comparison(client, retention_setup):
    today = date.today()
    response = await client.get(
        "/api/v1/analytics/retention",
        headers=_headers(retention_setup["admin_token"]),
        params={
            "date_from": (today - timedelta(days=29)).isoformat(),
            "date_to": today.isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    totals = data["totals"]
    assert totals["active_customers"] == 2
    assert totals["new_customers"] == 1
    assert totals["recurring_customers"] == 1
    assert totals["repeat_rate"] == 50.0
    assert totals["orders"] == 3
    assert totals["revenue"] == "450.00"
    assert totals["value_per_customer"] == "225.00"
    assert totals["historical_value_avg"] == "220.00"
    assert totals["at_risk"] == 2

    assert data["previous"]["active_customers"] == 1
    assert data["compare"]["active_delta"] == 1
    assert data["compare"]["recurring_delta"] == 1
    assert data["compare"]["revenue_delta"] == "370.00"
    assert len(data["cohorts"]) >= 1
    assert data["top_customers"][0]["orders"] == 2
    assert any(row["name"] == "Cliente C" for row in data["at_risk_customers"])


async def test_retention_requires_auth(client):
    response = await client.get("/api/v1/analytics/retention")
    assert response.status_code == 401
