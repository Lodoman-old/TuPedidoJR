"""Validación de ubicación al confirmar una entrega (geocerca)."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    return token, uuid.UUID(decode_access_token(token)["sub"])


async def _setup(client, db_session, *, courier_location="SRID=4326;POINT(-100.99 20.64)"):
    _customer_token, customer_id = await _register(
        client, "Cliente Geocerca", "cliente-geocerca@test.com"
    )
    courier_token, courier_user_id = await _register(
        client, "Repartidor Geocerca", "courier-geocerca@test.com"
    )
    owner_token, owner_id = await _register(
        client, "Dueño Geocerca", "owner-geocerca@test.com"
    )
    dp = DeliveryPerson(
        user_id=courier_user_id,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
        current_location=courier_location,
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Resto Geocerca",
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add_all([dp, restaurant])
    await db_session.commit()
    return {
        "courier_token": courier_token,
        "dp": dp,
        "customer_id": customer_id,
        "restaurant": restaurant,
    }


def _picked_order(data):
    return Order(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        restaurant_id=data["restaurant"].id,
        delivery_person_id=data["dp"].id,
        status="picked_up",
        delivery_mode="platform",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("125.00"),
        delivery_address="Calle Cliente 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="pending",
    )


async def test_delivery_rejected_when_far_and_accepted_when_near(client, db_session):
    data = await _setup(client, db_session)
    order = _picked_order(data)
    db_session.add(order)
    await db_session.commit()

    far = await client.post(
        f"/api/v1/delivery/deliver/{order.id}",
        json={"lat": 20.69, "lng": -101.05},
        headers=_headers(data["courier_token"]),
    )
    assert far.status_code == 400
    assert "estás a" in far.json()["detail"].lower()
    await db_session.refresh(order)
    assert order.status == "picked_up"

    near = await client.post(
        f"/api/v1/delivery/deliver/{order.id}",
        json={"lat": 20.6401, "lng": -100.9901},
        headers=_headers(data["courier_token"]),
    )
    assert near.status_code == 200, near.text
    assert near.json()["status"] == "delivered"


async def test_delivery_uses_saved_courier_location_and_requires_it(client, db_session):
    data = await _setup(client, db_session, courier_location=None)
    order = _picked_order(data)
    db_session.add(order)
    await db_session.commit()

    missing = await client.post(
        f"/api/v1/delivery/deliver/{order.id}",
        headers=_headers(data["courier_token"]),
    )
    assert missing.status_code == 400
    assert "activa tu ubicación" in missing.json()["detail"].lower()

    await db_session.execute(
        text(
            "UPDATE delivery_persons SET current_location = "
            "ST_SetSRID(ST_MakePoint(-100.99, 20.64), 4326) WHERE id = :id"
        ),
        {"id": data["dp"].id},
    )
    await db_session.commit()
    ok = await client.post(
        f"/api/v1/delivery/deliver/{order.id}",
        headers=_headers(data["courier_token"]),
    )
    assert ok.status_code == 200, ok.text


async def test_delivery_geofence_can_be_disabled(client, db_session):
    data = await _setup(client, db_session)
    await set_setting(db_session, "DELIVERY_GEOFENCE_ENABLED", "false")
    await db_session.commit()
    order = _picked_order(data)
    db_session.add(order)
    await db_session.commit()

    resp = await client.post(
        f"/api/v1/delivery/deliver/{order.id}",
        json={"lat": 20.69, "lng": -101.05},
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 200, resp.text
