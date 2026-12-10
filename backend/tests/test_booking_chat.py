"""Chat interno para citas, rentas y alojamiento."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.core.security import decode_access_token
from app.models.appointment import Appointment
from app.models.rental_booking import RentalBooking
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


@pytest.fixture(autouse=True)
def no_booking_push(monkeypatch):
    from app.api.v1 import booking_chat

    monkeypatch.setattr(booking_chat, "schedule_booking_chat", lambda *_: None)


@pytest.fixture
async def booking_admin_token(client: AsyncClient, db_session):
    token = await _register(client, "booking-chat-admin@test.com", "Admin Reserva")
    user = await db_session.get(User, uuid.UUID(decode_access_token(token)["sub"]))
    user.is_superuser = True
    await db_session.commit()
    return token


@pytest.fixture
async def booking_chat_setup(client: AsyncClient, db_session):
    client_token = await _register(client, "booking-chat-client@test.com", "Cliente Reserva")
    owner_token = await _register(client, "booking-chat-owner@test.com", "Negocio Reserva")
    other_token = await _register(client, "booking-chat-other@test.com", "Otro Cliente")
    client_id = uuid.UUID(decode_access_token(client_token)["sub"])
    owner_id = uuid.UUID(decode_access_token(owner_token)["sub"])

    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=owner_id,
        name="Salón Chat",
        business_type="rental",
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Chat",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    now = datetime.now(timezone.utc)
    appointment = Appointment(
        restaurant_id=restaurant.id,
        client_user_id=client_id,
        client_name="Cliente Cita",
        start_at=now + timedelta(days=1),
        end_at=now + timedelta(days=1, hours=1),
        status="confirmed",
        price=Decimal("200.00"),
    )
    rental = RentalBooking(
        restaurant_id=restaurant.id,
        client_user_id=client_id,
        client_name="Cliente Renta",
        start_at=now + timedelta(days=2),
        end_at=now + timedelta(days=2, hours=2),
        booking_kind="rental",
        status="confirmed",
    )
    lodging = RentalBooking(
        restaurant_id=restaurant.id,
        client_user_id=client_id,
        client_name="Huésped",
        start_at=now + timedelta(days=3),
        end_at=now + timedelta(days=5),
        booking_kind="lodging",
        status="confirmed",
    )
    db_session.add(restaurant)
    await db_session.flush()
    db_session.add_all([appointment, rental, lodging])
    await db_session.commit()
    return {
        "client_token": client_token,
        "owner_token": owner_token,
        "other_token": other_token,
        "appointment": appointment,
        "rental": rental,
        "lodging": lodging,
    }


async def test_booking_chat_appointment_and_rental(client, booking_chat_setup):
    data = booking_chat_setup
    for context_type, item in (
        ("appointment", data["appointment"]),
        ("rental", data["rental"]),
        ("lodging", data["lodging"]),
    ):
        sent = await client.post(
            f"/api/v1/booking-chat/thread/{context_type}/{item.id}",
            headers=_headers(data["client_token"]),
            json={"body": f"Hola sobre mi {context_type}", "attachment_url": "/static/uploads/demo.webp"},
        )
        assert sent.status_code == 201, sent.text
        assert sent.json()["attachment_type"] == "image"
        assert sent.json()["mine"] is True

        owner_thread = await client.get(
            f"/api/v1/booking-chat/thread/{context_type}/{item.id}",
            headers=_headers(data["owner_token"]),
        )
        assert owner_thread.status_code == 200, owner_thread.text
        assert owner_thread.json()["other_label"] == "Cliente"
        assert owner_thread.json()["messages"][0]["body"] == f"Hola sobre mi {context_type}"


async def test_booking_chat_permissions_and_unread(client, booking_chat_setup):
    data = booking_chat_setup
    item = data["appointment"]
    await client.post(
        f"/api/v1/booking-chat/thread/appointment/{item.id}",
        headers=_headers(data["client_token"]),
        json={"body": "Mensaje para el negocio"},
    )

    denied = await client.get(
        f"/api/v1/booking-chat/thread/appointment/{item.id}",
        headers=_headers(data["other_token"]),
    )
    assert denied.status_code == 403

    owner_unread = await client.get(
        "/api/v1/booking-chat/unread",
        headers=_headers(data["owner_token"]),
    )
    assert owner_unread.status_code == 200, owner_unread.text
    assert owner_unread.json()["total"] >= 1

    customer_unread = await client.get(
        "/api/v1/booking-chat/unread",
        headers=_headers(data["client_token"]),
    )
    assert customer_unread.status_code == 200
    assert isinstance(customer_unread.json()["threads"], list)


async def test_booking_chat_rejects_empty_message(client, booking_chat_setup):
    item = booking_chat_setup["rental"]
    response = await client.post(
        f"/api/v1/booking-chat/thread/rental/{item.id}",
        headers=_headers(booking_chat_setup["client_token"]),
        json={"body": "   "},
    )
    assert response.status_code == 400


async def test_admin_booking_threads_grouped_and_paginated(
    client, booking_chat_setup, booking_admin_token,
):
    data = booking_chat_setup
    item = data["appointment"]
    sent = await client.post(
        f"/api/v1/booking-chat/thread/appointment/{item.id}",
        headers=_headers(data["client_token"]),
        json={"body": "Hilo de cita para moderar"},
    )
    assert sent.status_code == 201, sent.text

    threads = await client.get(
        "/api/v1/admin/chat/threads",
        headers=_headers(booking_admin_token),
        params={"kind": "appointment", "page": 1, "per_page": 20},
    )
    assert threads.status_code == 200, threads.text
    payload = threads.json()
    row = next(
        thread for thread in payload["items"]
        if thread["kind"] == "appointment"
        and thread["thread_id"] == str(item.id)
    )
    assert row["label"].startswith("Cita #")
    assert row["messages"] >= 1
    assert row["last_message"] == "Hilo de cita para moderar"

    detail = await client.get(
        "/api/v1/booking-chat/admin/messages",
        headers=_headers(booking_admin_token),
        params={
            "context_type": "appointment",
            "context_id": str(item.id),
            "include_deleted": "true",
            "limit": 300,
        },
    )
    assert detail.status_code == 200, detail.text
    assert any(item["body"] == "Hilo de cita para moderar" for item in detail.json())


async def test_admin_can_moderate_booking_chat(
    client, booking_chat_setup, booking_admin_token,
):
    data = booking_chat_setup
    item = data["appointment"]
    sent = await client.post(
        f"/api/v1/booking-chat/thread/appointment/{item.id}",
        headers=_headers(data["client_token"]),
        json={"body": "Mensaje para moderar reserva"},
    )
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["id"]

    listing = await client.get(
        "/api/v1/booking-chat/admin/messages",
        headers=_headers(booking_admin_token),
    )
    assert listing.status_code == 200, listing.text
    assert any(row["id"] == message_id for row in listing.json())

    hidden = await client.delete(
        f"/api/v1/booking-chat/admin/messages/{message_id}",
        headers=_headers(booking_admin_token),
    )
    assert hidden.status_code == 200, hidden.text

    customer_view = await client.get(
        f"/api/v1/booking-chat/thread/appointment/{item.id}",
        headers=_headers(data["client_token"]),
    )
    row = next(
        message for message in customer_view.json()["messages"]
        if message["id"] == message_id
    )
    assert row["deleted"] is True
    assert row["body"] == ""

    restored = await client.post(
        f"/api/v1/booking-chat/admin/messages/{message_id}/restore",
        headers=_headers(booking_admin_token),
    )
    assert restored.status_code == 200, restored.text

