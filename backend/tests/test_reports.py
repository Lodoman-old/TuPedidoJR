"""Reportes: todos los negocios y cifras claras."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core.security import decode_access_token
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User


@pytest.fixture
async def admin_token(client, db_session):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": "Admin Reportes", "email": "admin-reports@test.com", "password": "pass1234"},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    user = await db_session.get(User, uuid.UUID(decode_access_token(token)["sub"]))
    user.is_superuser = True
    await db_session.commit()
    return token


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


async def test_report_includes_all_business_types(
    client, db_session, admin_token,
):
    admin_id = decode_access_token(admin_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=admin_id,
        name="Resto Reporte",
        business_type="restaurant",
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    store = Restaurant(
        id=uuid.uuid4(),
        owner_id=admin_id,
        name="Tienda Sin Pedidos",
        business_type="store",
        location="SRID=4326;POINT(-99.14 19.44)",
        address="Calle 2",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add_all([restaurant, store])
    await db_session.flush()
    order = Order(
        user_id=admin_id,
        restaurant_id=restaurant.id,
        status="delivered",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("130.00"),
        delivery_address="Calle 1",
        delivery_location="SRID=4326;POINT(-99.13 19.43)",
        payment_method="cash",
        payment_status="paid",
        platform_commission=Decimal("5.00"),
        flat_usage_fee=Decimal("5.00"),
        delivery_earnings=Decimal("25.00"),
        discount_amount=Decimal("0.00"),
        placed_at=datetime.now(timezone.utc),
        delivered_at=datetime.now(timezone.utc),
        referral_credit_amount=Decimal("0.00"),
        membership_discount=Decimal("0.00"),
    )
    db_session.add(order)
    await db_session.commit()

    resp = await client.get(
        "/api/v1/reports/summary",
        headers=_headers(admin_token),
        params={
            "date_from": date.today().isoformat(),
            "date_to": date.today().isoformat(),
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    by_id = {row["restaurant_id"]: row for row in data["by_restaurant"]}
    assert str(store.id) in by_id
    assert by_id[str(store.id)]["orders"] == 0
    assert by_id[str(store.id)]["business_type"] == "store"
    assert by_id[str(restaurant.id)]["subtotal"] == "100.00"
    assert by_id[str(restaurant.id)]["delivery_earnings"] == "25.00"
    day = next(row for row in data["daily"] if row["date"] == date.today().isoformat())
    assert day["delivery_earnings"] == "25.00"
    assert day["total"] == "130.00"
    assert data["totals"]["net_restaurant"] == "95.00"

    csv_resp = await client.get(
        "/api/v1/reports/orders.csv",
        headers=_headers(admin_token),
        params={
            "date_from": date.today().isoformat(),
            "date_to": date.today().isoformat(),
        },
    )
    assert csv_resp.status_code == 200
    assert "Negocio" in csv_resp.text.splitlines()[0]
