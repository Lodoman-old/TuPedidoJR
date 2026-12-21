"""Recordatorios automáticos de reseña y puntos por calificar."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.review import Review
from app.models.user import User
from app.services import review_reminder_service
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["access_token"]


async def _setup(client, db_session):
    owner_token = await _register(client, "Owner Reseña", "owner-resena@test.com")
    customer_token = await _register(
        client, "Cliente Reseña", "cliente-resena@test.com"
    )
    owner_id = decode_access_token(owner_token)["sub"]
    customer_id = decode_access_token(customer_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Taquería Reseña",
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.commit()
    return customer_token, customer_id, restaurant


async def _delivered_order(db_session, customer_id, restaurant, hours_ago=3):
    now = datetime.now(timezone.utc)
    order = Order(
        user_id=uuid.UUID(customer_id),
        restaurant_id=restaurant.id,
        status="delivered",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("130.00"),
        delivery_address="Calle Prueba 123",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="paid",
        delivery_mode="platform",
        fulfillment_type="delivery",
        delivery_earnings=Decimal("25.00"),
        placed_at=now - timedelta(hours=hours_ago + 1),
        delivered_at=now - timedelta(hours=hours_ago),
    )
    db_session.add(order)
    await db_session.commit()
    await db_session.refresh(order)
    return order


async def test_review_reminder_push_once_after_delay_and_skips_reviewed(
    client, db_session, monkeypatch
):
    _token, customer_id, restaurant = await _setup(client, db_session)
    now = datetime.now(timezone.utc)
    eligible = await _delivered_order(db_session, customer_id, restaurant, hours_ago=3)
    too_recent = await _delivered_order(
        db_session, customer_id, restaurant, hours_ago=1
    )
    reviewed = await _delivered_order(db_session, customer_id, restaurant, hours_ago=4)
    db_session.add(
        Review(
            order_id=reviewed.id,
            user_id=uuid.UUID(customer_id),
            restaurant_id=restaurant.id,
            rating=5,
            comment="Muy bien",
        )
    )
    await db_session.commit()

    push_calls = []

    async def fake_push(db, user_id, title, body, data=None, style=None):
        push_calls.append((str(user_id), title, body, data))
        return {"sent": 1, "failed": 0, "deactivated": 0}

    async def fake_email(*args, **kwargs):
        raise AssertionError("No debe enviar correo si el push se entregó")

    monkeypatch.setattr(review_reminder_service, "send_to_user", fake_push)
    monkeypatch.setattr(
        review_reminder_service, "send_review_reminder_email", fake_email
    )
    stats = await review_reminder_service.send_review_reminders(db_session, now)
    assert stats["sent"] == 1
    assert stats["push"] == 1
    assert len(push_calls) == 1
    user_id, title, body, data = push_calls[0]
    assert user_id == customer_id
    assert "¿Cómo estuvo tu pedido?" in title
    assert "Taquería Reseña" in body
    assert data["order_id"] == str(eligible.id)
    assert data["url"] == f"/web/orders/{eligible.id}#reviewSection"

    await db_session.refresh(eligible)
    await db_session.refresh(too_recent)
    await db_session.refresh(reviewed)
    assert eligible.review_requested_at is not None
    assert eligible.review_reminder_sent_at is not None
    assert too_recent.review_requested_at is None
    assert reviewed.review_requested_at is None

    stats_again = await review_reminder_service.send_review_reminders(db_session, now)
    assert stats_again["sent"] == 0
    assert len(push_calls) == 1


async def test_review_reminder_email_fallback_and_guest_skip(
    client, db_session, monkeypatch
):
    token, customer_id, restaurant = await _setup(client, db_session)
    now = datetime.now(timezone.utc)
    order = await _delivered_order(db_session, customer_id, restaurant, hours_ago=3)
    email_calls = []

    async def fake_push(*args, **kwargs):
        return {"sent": 0, "failed": 0, "deactivated": 0}

    async def fake_email(db, to, name, business_name, review_url):
        email_calls.append((to, name, business_name, review_url))
        return True, "ok"

    monkeypatch.setattr(review_reminder_service, "send_to_user", fake_push)
    monkeypatch.setattr(
        review_reminder_service, "send_review_reminder_email", fake_email
    )
    stats = await review_reminder_service.send_review_reminders(db_session, now)
    assert stats["sent"] == 1
    assert stats["email"] == 1
    to, name, business_name, review_url = email_calls[0]
    assert to == "cliente-resena@test.com"
    assert name == "Cliente Reseña"
    assert business_name == "Taquería Reseña"
    assert review_url.endswith(f"/web/orders/{order.id}#reviewSection")

    # Invitado sin push: se marca como procesado, pero no se envía correo.
    guest = await client.post("/api/v1/auth/guest", json={})
    guest_id = decode_access_token(guest.json()["access_token"])["sub"]
    guest_order = await _delivered_order(
        db_session, guest_id, restaurant, hours_ago=3
    )
    stats_guest = await review_reminder_service.send_review_reminders(
        db_session, now
    )
    assert stats_guest["sent"] == 0
    assert stats_guest["skipped"] == 1
    await db_session.refresh(guest_order)
    assert guest_order.review_requested_at is not None
    assert guest_order.review_reminder_sent_at is None


async def test_first_review_awards_points_only_once(client, db_session):
    token, customer_id, restaurant = await _setup(client, db_session)
    order = await _delivered_order(db_session, customer_id, restaurant, hours_ago=3)
    await set_setting(db_session, "LOYALTY_REVIEW_POINTS", "15")
    user = await db_session.get(User, uuid.UUID(customer_id))
    before = int(user.loyalty_points or 0)

    first = await client.post(
        "/api/v1/reviews",
        json={
            "order_id": str(order.id),
            "restaurant_id": str(restaurant.id),
            "rating": 5,
            "comment": "Excelente",
        },
        headers=_headers(token),
    )
    assert first.status_code == 201, first.text
    assert first.json()["points_awarded"] == 15
    await db_session.refresh(user)
    assert int(user.loyalty_points or 0) == before + 15
    await db_session.refresh(order)
    assert order.review_points_awarded is True

    # La segunda reseña (repartidor) del mismo pedido ya no otorga puntos.
    from app.models.delivery_person import DeliveryPerson

    courier_user_id = decode_access_token(
        await _register(client, "Repartidor Reseña", "courier-resena@test.com")
    )["sub"]
    courier = DeliveryPerson(
        user_id=uuid.UUID(courier_user_id),
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
    )
    db_session.add(courier)
    await db_session.flush()
    order.delivery_person_id = courier.id
    await db_session.commit()
    second = await client.post(
        "/api/v1/reviews",
        json={
            "order_id": str(order.id),
            "delivery_person_id": str(courier.id),
            "rating": 4,
        },
        headers=_headers(token),
    )
    assert second.status_code == 201, second.text
    assert second.json()["points_awarded"] == 0
    await db_session.refresh(user)
    assert int(user.loyalty_points or 0) == before + 15
