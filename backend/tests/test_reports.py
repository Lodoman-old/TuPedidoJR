"""Reportes: todos los negocios y cifras claras."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core.security import decode_access_token
from app.models.appointment import Appointment
from app.models.order import Order
from app.models.rental_booking import RentalBooking, RentalBookingItem
from app.models.restaurant import Restaurant
from app.models.shipment import Shipment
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
    shipment = Shipment(
        store_id=store.id,
        created_by_id=admin_id,
        status="delivered",
        recipient_name="Cliente Envío",
        recipient_phone="5550000000",
        delivery_address="Calle 3",
        delivery_location="SRID=4326;POINT(-99.14 19.44)",
        package_description="Paquete de prueba",
        declared_value=Decimal("0.00"),
        collect_amount=Decimal("0.00"),
        amount_to_collect=Decimal("30.00"),
        shipping_paid_by="recipient",
        delivery_fee=Decimal("30.00"),
        platform_fee=Decimal("15.00"),
        store_charge=Decimal("15.00"),
        store_credit=Decimal("0.00"),
        courier_earnings=Decimal("30.00"),
        payment_status="pending",
        cod_status="pending",
        external_reference="REP-1",
    )
    db_session.add(shipment)
    booking = RentalBooking(
        restaurant_id=restaurant.id,
        client_user_id=admin_id,
        client_name="Huésped Reporte",
        start_at=datetime.now(timezone.utc) - timedelta(days=2),
        end_at=datetime.now(timezone.utc),
        booking_kind="lodging",
        status="checked_out",
        payment_method="cash",
        payment_status="paid",
        payment_mode="cash",
        adults=2,
        children=0,
        business_fee=Decimal("5.00"),
        platform_fee=Decimal("15.00"),
        business_credit=Decimal("500.00"),
        business_debt=Decimal("0.00"),
    )
    booking.items.append(
        RentalBookingItem(
            name="Habitación",
            quantity=1,
            unit_price=Decimal("500.00"),
            duration_min=2880,
            start_at=datetime.now(timezone.utc) - timedelta(days=2),
            end_at=datetime.now(timezone.utc),
            subtotal=Decimal("500.00"),
        )
    )
    db_session.add(booking)
    appointment = Appointment(
        restaurant_id=restaurant.id,
        client_name="Cliente Cita",
        client_phone="5550000000",
        start_at=datetime.now(timezone.utc) - timedelta(hours=1),
        end_at=datetime.now(timezone.utc),
        status="completed",
        price=Decimal("200.00"),
        business_fee=Decimal("5.00"),
        platform_fee=Decimal("15.00"),
        business_credit=Decimal("195.00"),
        business_debt=Decimal("0.00"),
    )
    db_session.add(appointment)
    rental = RentalBooking(
        restaurant_id=restaurant.id,
        client_user_id=admin_id,
        client_name="Cliente Renta",
        start_at=datetime.now(timezone.utc) - timedelta(hours=2),
        end_at=datetime.now(timezone.utc),
        booking_kind="rental",
        status="completed",
        payment_method="cash",
        payment_status="paid",
        payment_mode="cash",
        adults=1,
        children=0,
        business_fee=Decimal("5.00"),
        platform_fee=Decimal("15.00"),
        business_credit=Decimal("295.00"),
        business_debt=Decimal("0.00"),
    )
    rental.items.append(
        RentalBookingItem(
            name="Salón",
            quantity=1,
            unit_price=Decimal("300.00"),
            duration_min=120,
            start_at=datetime.now(timezone.utc) - timedelta(hours=2),
            end_at=datetime.now(timezone.utc),
            subtotal=Decimal("300.00"),
        )
    )
    db_session.add(rental)
    await db_session.commit()

    range_from = (date.today() - timedelta(days=2)).isoformat()
    range_to = date.today().isoformat()
    resp = await client.get(
        "/api/v1/reports/summary",
        headers=_headers(admin_token),
        params={
            "date_from": range_from,
            "date_to": range_to,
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
    day = next(row for row in data["daily"] if row["orders"] > 0)
    assert day["delivery_earnings"] == "25.00"
    assert day["total"] == "130.00"
    assert data["totals"]["net_restaurant"] == "95.00"
    assert data["shipment_totals"]["count"] == 1
    assert data["shipment_totals"]["courier_earnings"] == "30.00"
    assert data["shipment_totals"]["store_charge"] == "15.00"
    assert data["lodging_totals"]["count"] == 1
    assert data["lodging_totals"]["subtotal"] == "500.00"
    assert data["lodging_totals"]["business_fee"] == "5.00"
    assert data["lodging_totals"]["business_credit"] == "500.00"
    assert data["service_totals"]["count"] == 1
    assert data["service_totals"]["sales"] == "200.00"
    assert data["service_totals"]["business_fee"] == "5.00"
    assert data["rental_totals"]["count"] == 1
    assert data["rental_totals"]["subtotal"] == "300.00"
    assert data["rental_totals"]["business_credit"] == "295.00"

    csv_resp = await client.get(
        "/api/v1/reports/orders.csv",
        headers=_headers(admin_token),
        params={
            "date_from": range_from,
            "date_to": range_to,
        },
    )
    assert csv_resp.status_code == 200
    assert "Negocio" in csv_resp.text.splitlines()[0]
