"""Analítica: embudo, productos, clientes y exportación."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core.security import decode_access_token
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.schedule_service import local_today


@pytest.fixture
async def admin_token(client, db_session):
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Admin Analítica",
            "email": "admin-analitica@test.com",
            "password": "pass1234",
        },
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    user = await db_session.get(User, uuid.UUID(decode_access_token(token)["sub"]))
    user.is_superuser = True
    await db_session.commit()
    return token


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


async def _seed_order(db_session, admin_token):
    admin_id = uuid.UUID(decode_access_token(admin_token)["sub"])
    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=admin_id,
        name="Taquería Analítica",
        business_type="restaurant",
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle Analítica",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.flush()
    order = Order(
        user_id=admin_id,
        restaurant_id=restaurant.id,
        status="delivered",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("130.00"),
        delivery_address="Calle Analítica",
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
    await db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            name="Taco al pastor",
            quantity=2,
            unit_price=Decimal("50.00"),
            subtotal=Decimal("100.00"),
        )
    )
    await db_session.commit()
    return restaurant, order


async def test_analytics_summary_funnel_products_and_csv(
    client, db_session, admin_token,
):
    restaurant, _order = await _seed_order(db_session, admin_token)
    today = await local_today(db_session)
    events = [
        ("business_view", "v-1"),
        ("business_view", "v-2"),
        ("add_to_cart", "v-1"),
        ("checkout_start", "v-1"),
    ]
    for event_type, visitor in events:
        response = await client.post(
            "/api/v1/analytics/event",
            json={
                "event_type": event_type,
                "restaurant_id": str(restaurant.id),
                "visitor_id": visitor,
                "path": f"/web/restaurants/{restaurant.id}",
                "data": {"menu_item_id": "item-1", "name": "Taco al pastor", "quantity": 2},
            },
        )
        assert response.status_code == 204, response.text

    response = await client.get(
        "/api/v1/analytics/summary",
        headers=_headers(admin_token),
        params={
            "date_from": today.isoformat(),
            "date_to": today.isoformat(),
            "restaurant_id": str(restaurant.id),
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["scope"]["restaurant_name"] == "Taquería Analítica"
    assert data["totals"]["visits"] == 2
    assert data["totals"]["unique_visitors"] == 2
    assert data["totals"]["cart_adds"] == 1
    assert data["totals"]["checkouts"] == 1
    assert data["totals"]["orders"] == 1
    assert data["totals"]["revenue"] == "130.00"
    assert data["totals"]["conversion"] == 50.0
    assert data["funnel"][0]["value"] == 2
    assert data["top_products"][0]["name"] == "Taco al pastor"
    assert data["top_products"][0]["quantity"] == 2
    assert data["top_products"][0]["revenue"] == "100.00"
    assert data["businesses"] == []

    export = await client.get(
        "/api/v1/analytics/export.csv",
        headers=_headers(admin_token),
        params={
            "report": "products",
            "date_from": today.isoformat(),
            "date_to": today.isoformat(),
            "restaurant_id": str(restaurant.id),
        },
    )
    assert export.status_code == 200
    assert "Producto" in export.text.splitlines()[0]
    assert "Taco al pastor" in export.text


async def test_analytics_admin_compares_businesses(
    client, db_session, admin_token,
):
    restaurant, _order = await _seed_order(db_session, admin_token)
    await client.post(
        "/api/v1/analytics/event",
        json={
            "event_type": "business_view",
            "restaurant_id": str(restaurant.id),
            "visitor_id": "v-admin",
        },
    )
    response = await client.get(
        "/api/v1/analytics/summary",
        headers=_headers(admin_token),
    )
    assert response.status_code == 200, response.text
    data = response.json()
    row = next(
        item for item in data["businesses"]
        if item["restaurant_id"] == str(restaurant.id)
    )
    assert row["visits"] == 1
    assert row["orders"] == 1
    assert row["revenue"] == "130.00"


async def test_analytics_includes_appointments_rentals_and_lodging(
    client, db_session, admin_token,
):
    from app.models.appointment import Appointment
    from app.models.business_service import BusinessService
    from app.models.rental_booking import RentalBooking, RentalBookingItem

    restaurant, _order = await _seed_order(db_session, admin_token)
    today = await local_today(db_session)
    admin_id = uuid.UUID(decode_access_token(admin_token)["sub"])
    now = datetime.now(timezone.utc)
    service = BusinessService(
        restaurant_id=restaurant.id,
        name="Corte de cabello",
        duration_min=30,
        price=Decimal("200.00"),
        is_active=True,
    )
    db_session.add(service)
    await db_session.flush()
    db_session.add(
        Appointment(
            restaurant_id=restaurant.id,
            service_id=service.id,
            client_user_id=admin_id,
            client_name="Cliente Cita",
            start_at=now - timedelta(minutes=30),
            end_at=now,
            status="completed",
            price=Decimal("200.00"),
            business_fee=Decimal("5.00"),
            platform_fee=Decimal("15.00"),
        )
    )
    rental = RentalBooking(
        restaurant_id=restaurant.id,
        client_user_id=admin_id,
        client_name="Cliente Renta",
        start_at=now - timedelta(hours=2),
        end_at=now,
        booking_kind="rental",
        status="completed",
        business_fee=Decimal("5.00"),
        platform_fee=Decimal("15.00"),
    )
    rental.items.append(
        RentalBookingItem(
            name="Salón de fiestas",
            quantity=1,
            unit_price=Decimal("300.00"),
            duration_min=120,
            start_at=now - timedelta(hours=2),
            end_at=now,
            subtotal=Decimal("300.00"),
        )
    )
    db_session.add(rental)
    lodging = RentalBooking(
        restaurant_id=restaurant.id,
        client_user_id=admin_id,
        client_name="Huésped",
        start_at=now - timedelta(days=2),
        end_at=now,
        booking_kind="lodging",
        status="checked_out",
        adults=2,
        children=0,
        business_fee=Decimal("5.00"),
        platform_fee=Decimal("15.00"),
    )
    lodging.items.append(
        RentalBookingItem(
            name="Habitación doble",
            quantity=1,
            unit_price=Decimal("250.00"),
            duration_min=2880,
            start_at=now - timedelta(days=2),
            end_at=now,
            subtotal=Decimal("500.00"),
        )
    )
    db_session.add(lodging)
    await db_session.commit()

    for visitor in ("v1", "v2", "v3", "v4"):
        await client.post(
            "/api/v1/analytics/event",
            json={
                "event_type": "business_view",
                "restaurant_id": str(restaurant.id),
                "visitor_id": visitor,
            },
        )

    response = await client.get(
        "/api/v1/analytics/summary",
        headers=_headers(admin_token),
        params={
            "date_from": today.isoformat(),
            "date_to": today.isoformat(),
            "restaurant_id": str(restaurant.id),
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    totals = data["totals"]
    assert totals["orders"] == 1
    assert totals["appointments"] == 1
    assert totals["rentals"] == 1
    assert totals["lodging"] == 1
    assert totals["transactions"] == 4
    assert totals["orders_revenue"] == "130.00"
    assert totals["appointments_revenue"] == "200.00"
    assert totals["rentals_revenue"] == "300.00"
    assert totals["lodging_revenue"] == "500.00"
    assert totals["revenue"] == "1130.00"
    assert totals["conversion"] == 100.0
    assert data["top_services"][0]["name"] == "Corte de cabello"
    assert data["top_services"][0]["revenue"] == "200.00"
    assert data["top_rentals"][0]["name"] == "Salón de fiestas"
    assert data["top_rentals"][0]["revenue"] == "300.00"
    assert data["top_lodging"][0]["name"] == "Habitación doble"
    assert data["top_lodging"][0]["nights"] == 2.0
    assert data["top_lodging"][0]["revenue"] == "500.00"
    day = next(
        row for row in data["by_day"]
        if row["date"] == today.isoformat()
    )
    assert day["transactions"] == 4
    assert day["sales"] == "1130.00"

    export = await client.get(
        "/api/v1/analytics/export.csv",
        headers=_headers(admin_token),
        params={
            "report": "services",
            "date_from": today.isoformat(),
            "date_to": today.isoformat(),
            "restaurant_id": str(restaurant.id),
        },
    )
    assert export.status_code == 200
    assert "Servicio" in export.text.splitlines()[0]
    assert "Corte de cabello" in export.text


async def test_analytics_business_can_only_see_own_business(
    client, db_session, admin_token,
):
    restaurant, _order = await _seed_order(db_session, admin_token)
    other = Restaurant(
        id=uuid.uuid4(),
        owner_id=uuid.UUID(decode_access_token(admin_token)["sub"]),
        name="Negocio Ajeno",
        business_type="store",
        location="SRID=4326;POINT(-99.14 19.44)",
        address="Calle 2",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(other)
    await db_session.commit()

    registered = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Dueño Analítico",
            "email": "dueno-analitica@test.com",
            "password": "pass1234",
        },
    )
    token = registered.json()["access_token"]
    user = await db_session.get(User, uuid.UUID(decode_access_token(token)["sub"]))
    restaurant.owner_id = user.id
    await db_session.commit()

    denied = await client.get(
        "/api/v1/analytics/summary",
        headers=_headers(token),
        params={"restaurant_id": str(other.id)},
    )
    assert denied.status_code == 403

    allowed = await client.get(
        "/api/v1/analytics/summary",
        headers=_headers(token),
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["scope"]["restaurant_id"] == str(restaurant.id)
