"""Chat para envíos, mandados, reservaciones y solicitudes."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.mandado import Mandado
from app.models.reservation import Reservation
from app.models.restaurant import Restaurant
from app.models.shipment import Shipment
from app.models.store_request import StoreRequest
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
def no_service_push(monkeypatch):
    from app.api.v1 import service_chat

    monkeypatch.setattr(service_chat, "schedule_service_chat", lambda *_: None)


@pytest.fixture
async def service_chat_setup(client: AsyncClient, db_session):
    customer_token = await _register(client, "service-chat-customer@test.com", "Cliente Servicio")
    owner_token = await _register(client, "service-chat-owner@test.com", "Negocio Servicio")
    courier_token = await _register(client, "service-chat-courier@test.com", "Repartidor Servicio")
    other_token = await _register(client, "service-chat-other@test.com", "Otro Servicio")
    customer_id = uuid.UUID(decode_access_token(customer_token)["sub"])
    owner_id = uuid.UUID(decode_access_token(owner_token)["sub"])
    courier_user_id = uuid.UUID(decode_access_token(courier_token)["sub"])

    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=owner_id,
        name="Negocio Servicio",
        business_type="store",
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Servicio",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    courier = DeliveryPerson(
        user_id=courier_user_id,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.8,
        total_deliveries=0,
    )
    db_session.add_all([restaurant, courier])
    await db_session.flush()

    shipment = Shipment(
        store_id=restaurant.id,
        created_by_id=owner_id,
        delivery_person_id=courier.id,
        status="accepted",
        recipient_name="Destinatario",
        recipient_phone="5550000000",
        delivery_address="Calle Destino",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        package_description="Paquete",
        delivery_fee=Decimal("30.00"),
    )
    mandado = Mandado(
        user_id=customer_id,
        delivery_person_id=courier.id,
        description="Comprar medicina",
        estimated_budget=Decimal("100.00"),
        estimated_total=Decimal("125.00"),
        delivery_address="Calle Mandado",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        status="accepted",
    )
    now = datetime.now(timezone.utc)
    reservation = Reservation(
        restaurant_id=restaurant.id,
        user_id=customer_id,
        reservation_at=now + timedelta(days=1),
        party_size=2,
        status="confirmed",
    )
    store_request = StoreRequest(
        store_id=restaurant.id,
        user_id=customer_id,
        description="Producto especial",
        delivery_address="Calle Solicitud",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        status="pending",
    )
    db_session.add_all([shipment, mandado, reservation, store_request])
    await db_session.commit()
    return {
        "customer_token": customer_token,
        "owner_token": owner_token,
        "courier_token": courier_token,
        "other_token": other_token,
        "shipment": shipment,
        "mandado": mandado,
        "reservation": reservation,
        "store_request": store_request,
    }


async def test_service_chat_all_contexts(client, service_chat_setup):
    data = service_chat_setup

    cases = [
        ("shipment", data["shipment"], data["owner_token"], data["courier_token"], "Negocio"),
        ("mandado", data["mandado"], data["customer_token"], data["courier_token"], "Cliente"),
        ("reservation", data["reservation"], data["customer_token"], data["owner_token"], "Cliente"),
        ("store_request", data["store_request"], data["customer_token"], data["owner_token"], "Cliente"),
    ]
    for context_type, item, sender_token, reader_token, expected_other in cases:
        sent = await client.post(
            f"/api/v1/service-chat/thread/{context_type}/{item.id}",
            headers=_headers(sender_token),
            json={"body": f"Hola {context_type}", "attachment_url": "/static/uploads/demo.webp"},
        )
        assert sent.status_code == 201, sent.text
        assert sent.json()["attachment_type"] == "image"

        thread = await client.get(
            f"/api/v1/service-chat/thread/{context_type}/{item.id}",
            headers=_headers(reader_token),
        )
        assert thread.status_code == 200, thread.text
        assert thread.json()["messages"][0]["body"] == f"Hola {context_type}"
        assert thread.json()["other_label"] == expected_other


async def test_service_chat_permissions_and_unread(client, service_chat_setup):
    data = service_chat_setup
    item = data["reservation"]
    await client.post(
        f"/api/v1/service-chat/thread/reservation/{item.id}",
        headers=_headers(data["customer_token"]),
        json={"body": "Mensaje de reservación"},
    )

    denied = await client.get(
        f"/api/v1/service-chat/thread/reservation/{item.id}",
        headers=_headers(data["other_token"]),
    )
    assert denied.status_code == 403

    unread = await client.get(
        "/api/v1/service-chat/unread",
        headers=_headers(data["owner_token"]),
    )
    assert unread.status_code == 200, unread.text
    assert unread.json()["total"] >= 1


async def test_service_chat_rejects_empty_message(client, service_chat_setup):
    item = service_chat_setup["store_request"]
    response = await client.post(
        f"/api/v1/service-chat/thread/store_request/{item.id}",
        headers=_headers(service_chat_setup["customer_token"]),
        json={"body": "   "},
    )
    assert response.status_code == 400

async def test_service_chat_cleanup_removes_old_media(client, service_chat_setup, db_session):
    from sqlalchemy import select
    from app.models.service_chat_message import ServiceChatMessage
    from app.services.chat_cleanup_service import cleanup_old_chats
    from app.services.file_service import UPLOAD_DIR

    data = service_chat_setup
    mandado = data["mandado"]
    mandado.status = "completed"
    mandado.updated_at = datetime.now(timezone.utc) - timedelta(days=8)
    await db_session.commit()

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    media = UPLOAD_DIR / "service-cleanup.webm"
    media.write_bytes(b"fake-audio")
    sent = await client.post(
        f"/api/v1/service-chat/thread/mandado/{mandado.id}",
        headers=_headers(data["customer_token"]),
        json={"body": None, "attachment_url": "/static/uploads/service-cleanup.webm"},
    )
    assert sent.status_code == 201, sent.text

    await cleanup_old_chats(db_session)
    assert not media.exists()

    rows = (
        await db_session.execute(
            select(ServiceChatMessage).where(
                ServiceChatMessage.context_type == "mandado",
                ServiceChatMessage.context_id == mandado.id,
            )
        )
    ).scalars().all()
    assert rows
    assert all(row.attachment_url is None for row in rows)
