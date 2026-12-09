"""Chat interno por pedido: cliente, negocio y repartidor."""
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
async def chat_setup(client: AsyncClient, db_session):
    customer_token = await _register(client, "chat-cliente@test.com", "Cliente Chat")
    owner_token = await _register(client, "chat-dueno@test.com", "Dueño Chat")
    courier_token = await _register(client, "chat-repartidor@test.com", "Repartidor Chat")
    other_token = await _register(client, "chat-otro@test.com", "Otro Cliente")

    customer_id = uuid.UUID(decode_access_token(customer_token)["sub"])
    owner_id = uuid.UUID(decode_access_token(owner_token)["sub"])
    courier_user_id = uuid.UUID(decode_access_token(courier_token)["sub"])

    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=owner_id,
        name="Taquería Chat",
        business_type="restaurant",
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Chat",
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
    order = Order(
        user_id=customer_id,
        restaurant_id=restaurant.id,
        delivery_person_id=courier.id,
        status="in_delivery",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("125.00"),
        delivery_address="Calle Chat",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="approved",
        placed_at=datetime.now(timezone.utc),
        referral_credit_amount=Decimal("0.00"),
        membership_discount=Decimal("0.00"),
    )
    db_session.add(order)
    await db_session.commit()
    return {
        "customer_token": customer_token,
        "owner_token": owner_token,
        "courier_token": courier_token,
        "other_token": other_token,
        "customer_id": customer_id,
        "owner_id": owner_id,
        "courier_user_id": courier_user_id,
        "restaurant": restaurant,
        "courier": courier,
        "order": order,
    }


async def test_customer_and_business_exchange_messages(client, chat_setup):
    data = chat_setup
    order_id = str(data["order"].id)

    sent = await client.post(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
        json={"body": "¿Ya está listo mi pedido?"},
    )
    assert sent.status_code == 201, sent.text
    assert sent.json()["mine"] is True

    owner_thread = await client.get(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["owner_token"]),
    )
    assert owner_thread.status_code == 200, owner_thread.text
    thread = owner_thread.json()
    assert thread["other_label"] == "Cliente"
    assert thread["unread"] == 1
    assert thread["messages"][0]["body"] == "¿Ya está listo mi pedido?"
    assert thread["messages"][0]["mine"] is False
    assert "phone" not in str(thread).lower()

    reply = await client.post(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["owner_token"]),
        json={"body": "En 10 minutos estará listo."},
    )
    assert reply.status_code == 201, reply.text

    customer_thread = await client.get(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
    )
    assert customer_thread.status_code == 200
    customer_data = customer_thread.json()
    assert customer_data["other_label"] == "Taquería Chat"
    assert customer_data["unread"] == 1
    assert len(customer_data["messages"]) == 2
    assert [row["sender_role"] for row in customer_data["messages"]] == [
        "customer",
        "business",
    ]

    again = await client.get(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
    )
    assert again.json()["unread"] == 0


async def test_customer_and_courier_chat_and_permissions(client, chat_setup):
    data = chat_setup
    order_id = str(data["order"].id)

    sent = await client.post(
        f"/api/v1/chat/orders/{order_id}/courier",
        headers=_headers(data["customer_token"]),
        json={"body": "¿Dónde estás?"},
    )
    assert sent.status_code == 201, sent.text

    courier_thread = await client.get(
        f"/api/v1/chat/orders/{order_id}/courier",
        headers=_headers(data["courier_token"]),
    )
    assert courier_thread.status_code == 200, courier_thread.text
    assert courier_thread.json()["messages"][0]["body"] == "¿Dónde estás?"
    assert courier_thread.json()["other_label"] == "Cliente"

    # El negocio no participa en el canal del repartidor.
    denied_business = await client.get(
        f"/api/v1/chat/orders/{order_id}/courier",
        headers=_headers(data["owner_token"]),
    )
    assert denied_business.status_code == 403

    # Un cliente ajeno no puede leer el chat.
    denied_other = await client.get(
        f"/api/v1/chat/orders/{order_id}/courier",
        headers=_headers(data["other_token"]),
    )
    assert denied_other.status_code == 403

    bad_channel = await client.get(
        f"/api/v1/chat/orders/{order_id}/otro",
        headers=_headers(data["customer_token"]),
    )
    assert bad_channel.status_code == 400


async def test_chat_rejects_empty_messages(client, chat_setup):
    order_id = str(chat_setup["order"].id)
    response = await client.post(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(chat_setup["customer_token"]),
        json={"body": "   "},
    )
    assert response.status_code == 400
