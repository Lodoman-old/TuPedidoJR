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


@pytest.fixture(autouse=True)
def no_chat_push(monkeypatch):
    from app.api.v1 import chat as chat_api

    monkeypatch.setattr(chat_api, "schedule_chat_message", lambda *_: None)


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
async def admin_token(client: AsyncClient, db_session):
    token = await _register(client, "chat-admin@test.com", "Admin Chat")
    user = await db_session.get(User, uuid.UUID(decode_access_token(token)["sub"]))
    user.is_superuser = True
    await db_session.commit()
    return token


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


async def test_business_and_courier_chat_for_order(
    client, chat_setup,
):
    data = chat_setup
    order_id = str(data["order"].id)
    sent = await client.post(
        f"/api/v1/chat/orders/{order_id}/business_courier",
        headers=_headers(data["owner_token"]),
        json={"body": "El pedido ya está listo para recoger."},
    )
    assert sent.status_code == 201, sent.text
    assert sent.json()["sender_role"] == "business"

    courier_thread = await client.get(
        f"/api/v1/chat/orders/{order_id}/business_courier",
        headers=_headers(data["courier_token"]),
    )
    assert courier_thread.status_code == 200, courier_thread.text
    assert courier_thread.json()["other_label"] == "Taquería Chat"
    assert courier_thread.json()["messages"][0]["body"] == (
        "El pedido ya está listo para recoger."
    )

    reply = await client.post(
        f"/api/v1/chat/orders/{order_id}/business_courier",
        headers=_headers(data["courier_token"]),
        json={"body": "Voy en camino."},
    )
    assert reply.status_code == 201, reply.text
    assert reply.json()["sender_role"] == "courier"

    customer_denied = await client.get(
        f"/api/v1/chat/orders/{order_id}/business_courier",
        headers=_headers(data["customer_token"]),
    )
    assert customer_denied.status_code == 403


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


async def test_chat_accepts_photo_and_returns_unread(client, chat_setup):
    data = chat_setup
    order_id = str(data["order"].id)

    sent = await client.post(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
        json={
            "body": "Así se ve el pedido",
            "attachment_url": "/static/uploads/chat-demo.webp",
        },
    )
    assert sent.status_code == 201, sent.text
    assert sent.json()["attachment_type"] == "image"
    assert sent.json()["attachment_url"] == "/static/uploads/chat-demo.webp"

    unread = await client.get(
        "/api/v1/chat/unread",
        headers=_headers(data["owner_token"]),
    )
    assert unread.status_code == 200, unread.text
    payload = unread.json()
    assert payload["total"] >= 1
    thread = next(
        row for row in payload["threads"]
        if row["order_id"] == order_id and row["channel"] == "business"
    )
    assert thread["unread"] == 1
    assert "Así se ve el pedido" in thread["last_message"]

    thread_response = await client.get(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["owner_token"]),
    )
    assert thread_response.status_code == 200
    assert thread_response.json()["messages"][0]["attachment_url"] == (
        "/static/uploads/chat-demo.webp"
    )

    after = await client.get(
        "/api/v1/chat/unread",
        headers=_headers(data["owner_token"]),
    )
    assert all(
        not (row["order_id"] == order_id and row["channel"] == "business")
        for row in after.json()["threads"]
    )


async def test_admin_chat_threads_group_order_messages(
    client, chat_setup, admin_token,
):
    data = chat_setup
    order_id = str(data["order"].id)
    sent = await client.post(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
        json={"body": "Hilo para moderación"},
    )
    assert sent.status_code == 201, sent.text

    threads = await client.get(
        "/api/v1/admin/chat/threads",
        headers=_headers(admin_token),
        params={"kind": "order", "page": 1, "per_page": 20},
    )
    assert threads.status_code == 200, threads.text
    payload = threads.json()
    row = next(
        item for item in payload["items"]
        if item["thread_id"] == order_id and item["channel"] == "business"
    )
    assert row["label"].startswith("Pedido #")
    assert row["messages"] >= 1
    assert row["last_at"] is not None

    detail = await client.get(
        "/api/v1/chat/admin/messages",
        headers=_headers(admin_token),
        params={
            "order_id": order_id,
            "channel": "business",
            "include_deleted": "true",
            "limit": 300,
        },
    )
    assert detail.status_code == 200, detail.text
    assert any(item["body"] == "Hilo para moderación" for item in detail.json())


async def test_admin_can_hide_and_restore_chat_message(
    client, chat_setup, admin_token,
):
    data = chat_setup
    order_id = str(data["order"].id)
    sent = await client.post(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
        json={"body": "Mensaje para moderar"},
    )
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["id"]

    listing = await client.get(
        "/api/v1/chat/admin/messages",
        headers=_headers(admin_token),
    )
    assert listing.status_code == 200, listing.text
    assert any(row["id"] == message_id for row in listing.json())

    hidden = await client.delete(
        f"/api/v1/chat/admin/messages/{message_id}",
        headers=_headers(admin_token),
    )
    assert hidden.status_code == 200, hidden.text

    customer_view = await client.get(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
    )
    row = next(
        item for item in customer_view.json()["messages"]
        if item["id"] == message_id
    )
    assert row["deleted"] is True
    assert row["body"] == ""

    restored = await client.post(
        f"/api/v1/chat/admin/messages/{message_id}/restore",
        headers=_headers(admin_token),
    )
    assert restored.status_code == 200, restored.text

    customer_view = await client.get(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
    )
    row = next(
        item for item in customer_view.json()["messages"]
        if item["id"] == message_id
    )
    assert row["deleted"] is False
    assert row["body"] == "Mensaje para moderar"


async def test_message_status_pagination_and_actions(client, chat_setup):
    data = chat_setup
    order_id = str(data["order"].id)
    path = f"/api/v1/chat/orders/{order_id}/courier"

    sent = await client.post(
        path,
        headers=_headers(data["customer_token"]),
        json={"body": "Primer mensaje"},
    )
    assert sent.status_code == 201
    message_id = sent.json()["id"]

    own_view = await client.get(path, headers=_headers(data["customer_token"]))
    own = next(row for row in own_view.json()["messages"] if row["id"] == message_id)
    assert own["read"] is False
    assert own["delivered"] is False

    courier_view = await client.get(path, headers=_headers(data["courier_token"]))
    assert courier_view.json()["messages"][-1]["mine"] is False

    after = await client.get(path, headers=_headers(data["customer_token"]))
    own = next(row for row in after.json()["messages"] if row["id"] == message_id)
    assert own["read"] is True
    assert own["delivered"] is True

    for index in range(12):
        await client.post(
            path,
            headers=_headers(data["customer_token"]),
            json={"body": f"Relleno {index}"},
        )
    paged = await client.get(
        path + "?limit=10", headers=_headers(data["customer_token"])
    )
    assert paged.status_code == 200
    assert paged.json()["has_more"] is True
    assert len(paged.json()["messages"]) == 10

    muted = await client.post(
        "/api/v1/chat-ops/mute",
        headers=_headers(data["customer_token"]),
        json={"kind": "order", "ref": order_id, "channel": "courier", "muted": True},
    )
    assert muted.status_code == 200 and muted.json()["muted"] is True
    state = await client.get(
        f"/api/v1/chat-ops/mute?kind=order&ref={order_id}&channel=courier",
        headers=_headers(data["customer_token"]),
    )
    assert state.json()["muted"] is True

    typing = await client.post(
        "/api/v1/chat-ops/typing",
        headers=_headers(data["customer_token"]),
        json={"kind": "order", "ref": order_id, "channel": "courier"},
    )
    assert typing.status_code == 200

    reported = await client.post(
        "/api/v1/chat-ops/report",
        headers=_headers(data["courier_token"]),
        json={
            "kind": "order",
            "ref": order_id,
            "channel": "courier",
            "message_id": message_id,
            "reason": "Mensaje ofensivo",
        },
    )
    assert reported.status_code == 200

    denied = await client.delete(
        f"/api/v1/chat-ops/messages/order/{message_id}?ref={order_id}&channel=courier",
        headers=_headers(data["courier_token"]),
    )
    assert denied.status_code == 403

    deleted = await client.delete(
        f"/api/v1/chat-ops/messages/order/{message_id}?ref={order_id}&channel=courier",
        headers=_headers(data["customer_token"]),
    )
    assert deleted.status_code == 200
    deleted_view = await client.get(path, headers=_headers(data["customer_token"]))
    row = next(row for row in deleted_view.json()["messages"] if row["id"] == message_id)
    assert row["deleted"] is True

async def test_chat_audio_upload(client, chat_setup):
    data = chat_setup
    response = await client.post(
        "/api/v1/upload/chat",
        headers=_headers(data["customer_token"]),
        files={
            "file": (
                "nota.webm",
                b"\x1a\x45\xdf\xa3audio-de-prueba",
                "audio/webm;codecs=opus",
            )
        },
    )
    assert response.status_code == 200, response.text
    url = response.json()["url"]
    assert url.endswith(".webm")

    order_id = str(data["order"].id)
    sent = await client.post(
        f"/api/v1/chat/orders/{order_id}/business",
        headers=_headers(data["customer_token"]),
        json={"body": None, "attachment_url": url},
    )
    assert sent.status_code == 201, sent.text
    assert sent.json()["attachment_type"] == "audio"

    rejected = await client.post(
        "/api/v1/upload/chat",
        headers=_headers(data["customer_token"]),
        files={"file": ("nota.txt", b"hola", "text/plain")},
    )
    assert rejected.status_code == 400

async def test_chat_cleanup_deletes_media_after_seven_days(client, chat_setup, db_session):
    from sqlalchemy import select
    from app.models.order_chat_message import OrderChatMessage
    from app.services.chat_cleanup_service import cleanup_old_chats
    from app.services.file_service import UPLOAD_DIR

    data = chat_setup
    order = data["order"]
    order.status = "delivered"
    order.updated_at = datetime.now(timezone.utc) - timedelta(days=8)
    await db_session.commit()

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    media = UPLOAD_DIR / "cleanup-media.webp"
    media.write_bytes(b"fake-image")
    order_id = str(order.id)
    path = f"/api/v1/chat/orders/{order_id}/business"

    text = await client.post(
        path, headers=_headers(data["customer_token"]), json={"body": "Texto viejo"}
    )
    assert text.status_code == 201
    attachment = await client.post(
        path,
        headers=_headers(data["customer_token"]),
        json={"body": None, "attachment_url": "/static/uploads/cleanup-media.webp"},
    )
    assert attachment.status_code == 201

    stats = await cleanup_old_chats(db_session)
    assert stats["files"] >= 1
    assert not media.exists()

    rows = (
        await db_session.execute(
            select(OrderChatMessage).where(OrderChatMessage.order_id == order.id)
        )
    ).scalars().all()
    assert any(row.body == "Texto viejo" for row in rows)
    assert all(row.attachment_url is None for row in rows)


async def test_chat_cleanup_removes_text_after_thirty_days(client, chat_setup, db_session):
    from sqlalchemy import func, select
    from app.models.order_chat_message import OrderChatMessage
    from app.services.chat_cleanup_service import cleanup_old_chats

    data = chat_setup
    order = data["order"]
    order.status = "delivered"
    order.updated_at = datetime.now(timezone.utc) - timedelta(days=31)
    await db_session.commit()

    order_id = str(order.id)
    path = f"/api/v1/chat/orders/{order_id}/business"
    sent = await client.post(
        path, headers=_headers(data["customer_token"]), json={"body": "Mensaje antiguo"}
    )
    assert sent.status_code == 201

    stats = await cleanup_old_chats(db_session)
    assert stats["messages"] >= 1

    remaining = await db_session.scalar(
        select(func.count(OrderChatMessage.id)).where(
            OrderChatMessage.order_id == order.id
        )
    )
    assert remaining == 0

async def test_chat_cleanup_keeps_reported_conversation(client, chat_setup, db_session):
    from sqlalchemy import func, select
    from app.models.order_chat_message import OrderChatMessage
    from app.services.chat_cleanup_service import cleanup_old_chats
    from app.services.file_service import UPLOAD_DIR

    data = chat_setup
    order = data["order"]
    order.status = "delivered"
    order.updated_at = datetime.now(timezone.utc) - timedelta(days=31)
    await db_session.commit()

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    media = UPLOAD_DIR / "cleanup-reported.webp"
    media.write_bytes(b"fake-image")
    order_id = str(order.id)
    path = f"/api/v1/chat/orders/{order_id}/business"
    sent = await client.post(
        path,
        headers=_headers(data["customer_token"]),
        json={"body": "Mensaje reportado", "attachment_url": "/static/uploads/cleanup-reported.webp"},
    )
    assert sent.status_code == 201, sent.text
    message_id = sent.json()["id"]

    reported = await client.post(
        "/api/v1/chat-ops/report",
        headers=_headers(data["owner_token"]),
        json={
            "kind": "order",
            "ref": order_id,
            "channel": "business",
            "message_id": message_id,
            "reason": "Prueba de conservación",
        },
    )
    assert reported.status_code == 200, reported.text

    await cleanup_old_chats(db_session)

    remaining = await db_session.scalar(
        select(func.count(OrderChatMessage.id)).where(
            OrderChatMessage.order_id == order.id
        )
    )
    assert remaining == 1
    assert media.exists()
