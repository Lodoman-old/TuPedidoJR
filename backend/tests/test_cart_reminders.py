"""Recordatorios de carrito abandonado Fase 2."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, text

from app.core.security import decode_access_token
from app.models.anonymous_cart import AnonymousCart
from app.models.menu_item import MenuItem
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services import cart_reminder_service, whatsapp_service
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


async def _create_restaurant(db_session, owner_id, name="Resto Carrito"):
    rid = uuid.uuid4()
    restaurant = Restaurant(
        id=rid,
        name=name,
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle Carrito 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.commit()
    return restaurant


async def _make_cart(
    db_session,
    *,
    token=None,
    user_id=None,
    restaurant_id=None,
    minutes_ago=50,
    phone=None,
    phone_verified=False,
    whatsapp_opt_in=False,
    items=None,
):
    now = datetime.now(timezone.utc)
    cart = AnonymousCart(
        token=str(token or uuid.uuid4()),
        payload=items if items is not None else [
            {"menu_item_id": str(uuid.uuid4()), "name": "Taco", "quantity": 2}
        ],
        restaurant_id=restaurant_id,
        user_id=user_id,
        phone=phone,
        phone_verified=phone_verified,
        whatsapp_opt_in=whatsapp_opt_in,
    )
    db_session.add(cart)
    await db_session.commit()
    await db_session.execute(
        text("UPDATE anonymous_carts SET updated_at = :ts WHERE id = :id"),
        {"ts": now - timedelta(minutes=minutes_ago), "id": cart.id},
    )
    await db_session.commit()
    await db_session.refresh(cart)
    return cart


async def test_registered_user_gets_push_once_and_window_is_respected(
    client, db_session, monkeypatch
):
    token = await _register(client, "Cliente Push", "cliente-push@test.com")
    user = await db_session.scalar(
        select(User).where(User.email == "cliente-push@test.com")
    )
    owner_id = decode_access_token(token)["sub"]
    restaurant = await _create_restaurant(db_session, owner_id)
    now = datetime.now(timezone.utc)

    eligible = await _make_cart(
        db_session,
        user_id=user.id,
        restaurant_id=restaurant.id,
        minutes_ago=50,
    )
    too_recent = await _make_cart(
        db_session, user_id=user.id, minutes_ago=20
    )
    too_old = await _make_cart(
        db_session, user_id=user.id, minutes_ago=25 * 60
    )

    push_calls = []
    email_calls = []

    async def fake_push(db, user_id, title, body, data=None, style=None):
        push_calls.append((str(user_id), title, body, data))
        return {"sent": 1, "failed": 0, "deactivated": 0}

    async def fake_email(*args, **kwargs):
        email_calls.append(args)
        return True, "ok"

    monkeypatch.setattr(cart_reminder_service, "send_to_user", fake_push)
    monkeypatch.setattr(
        cart_reminder_service, "send_abandoned_cart_email", fake_email
    )

    stats = await cart_reminder_service.send_cart_reminders(db_session, now)
    assert stats["sent"] == 1
    assert stats["push"] == 1
    assert stats["email"] == 0
    assert len(push_calls) == 1
    assert not email_calls
    sent_user_id, _title, body, data = push_calls[0]
    assert sent_user_id == str(user.id)
    assert "2 productos" in body
    assert data["cart_token"] == eligible.token
    assert data["url"] == f"/web/cart?carrito={eligible.token}"

    await db_session.refresh(eligible)
    await db_session.refresh(too_recent)
    await db_session.refresh(too_old)
    assert eligible.reminder_sent_at is not None
    assert eligible.reminder_channel == "push"
    assert too_recent.reminder_sent_at is None
    assert too_old.reminder_sent_at is None

    stats_again = await cart_reminder_service.send_cart_reminders(db_session, now)
    assert stats_again["sent"] == 0
    assert len(push_calls) == 1


async def test_registered_user_falls_back_to_email(client, db_session, monkeypatch):
    token = await _register(client, "Cliente Correo", "cliente-correo@test.com")
    user = await db_session.scalar(
        select(User).where(User.email == "cliente-correo@test.com")
    )
    cart = await _make_cart(db_session, user_id=user.id, minutes_ago=60)
    email_calls = []

    async def fake_push(*args, **kwargs):
        return {"sent": 0, "failed": 0, "deactivated": 0}

    async def fake_email(db, to, name, business_name, count, recovery_url):
        email_calls.append((to, name, business_name, count, recovery_url))
        return True, "ok"

    monkeypatch.setattr(cart_reminder_service, "send_to_user", fake_push)
    monkeypatch.setattr(
        cart_reminder_service, "send_abandoned_cart_email", fake_email
    )
    stats = await cart_reminder_service.send_cart_reminders(
        db_session, datetime.now(timezone.utc)
    )
    assert stats["sent"] == 1
    assert stats["email"] == 1
    assert len(email_calls) == 1
    to, name, business_name, count, link = email_calls[0]
    assert to == "cliente-correo@test.com"
    assert name == "Cliente Correo"
    assert business_name == "TuPedidoJR"
    assert count == 2
    assert link.endswith(f"/web/cart?carrito={cart.token}")
    await db_session.refresh(cart)
    assert cart.reminder_channel == "email"


async def test_whatsapp_requires_opt_in_and_verified_phone(
    client, db_session, monkeypatch
):
    owner_token = await _register(client, "Owner WA", "owner-wa@test.com")
    owner_id = decode_access_token(owner_token)["sub"]
    restaurant = await _create_restaurant(db_session, owner_id, "Taquería WA")
    cart_ok = await _make_cart(
        db_session,
        restaurant_id=restaurant.id,
        phone="4121234567",
        phone_verified=True,
        whatsapp_opt_in=True,
        minutes_ago=50,
    )
    cart_no_opt_in = await _make_cart(
        db_session,
        phone="4121234568",
        phone_verified=True,
        whatsapp_opt_in=False,
        minutes_ago=50,
    )
    cart_unverified = await _make_cart(
        db_session,
        phone="4121234569",
        phone_verified=False,
        whatsapp_opt_in=True,
        minutes_ago=50,
    )
    wa_calls = []

    async def fake_whatsapp(db, phone, customer_name, business_name, recovery_url):
        wa_calls.append((phone, customer_name, business_name, recovery_url))
        return "wamid.1"

    monkeypatch.setattr(
        cart_reminder_service, "send_whatsapp_cart_reminder", fake_whatsapp
    )
    stats = await cart_reminder_service.send_cart_reminders(
        db_session, datetime.now(timezone.utc)
    )
    assert stats["sent"] == 1
    assert stats["whatsapp"] == 1
    assert len(wa_calls) == 1
    phone, _name, business_name, link = wa_calls[0]
    assert phone == "4121234567"
    assert business_name == "Taquería WA"
    assert f"/web/cart?carrito={cart_ok.token}" in link
    await db_session.refresh(cart_ok)
    await db_session.refresh(cart_no_opt_in)
    await db_session.refresh(cart_unverified)
    assert cart_ok.reminder_channel == "whatsapp"
    assert cart_no_opt_in.reminder_sent_at is None
    assert cart_unverified.reminder_sent_at is None


async def test_cleanup_old_carts(client, db_session):
    owner_token = await _register(client, "Owner Clean", "owner-clean@test.com")
    owner_id = decode_access_token(owner_token)["sub"]
    restaurant = await _create_restaurant(db_session, owner_id)
    old_cart = await _make_cart(
        db_session,
        restaurant_id=restaurant.id,
        minutes_ago=40 * 24 * 60,
    )
    recent_cart = await _make_cart(
        db_session,
        restaurant_id=restaurant.id,
        minutes_ago=2 * 24 * 60,
    )
    removed = await cart_reminder_service.cleanup_old_carts(
        db_session, datetime.now(timezone.utc), days=30
    )
    assert removed == 1
    assert await db_session.get(AnonymousCart, old_cart.id) is None
    assert await db_session.get(AnonymousCart, recent_cart.id) is not None


async def test_guest_profile_saves_whatsapp_consent(client, db_session):
    guest = await client.post("/api/v1/auth/guest", json={})
    assert guest.status_code == 201, guest.text
    guest_token = guest.json()["access_token"]
    guest_id = decode_access_token(guest_token)["sub"]
    token = str(uuid.uuid4())
    saved = await client.put(
        f"/api/v1/cart/anonymous/{token}",
        json={
            "items": [{"menu_item_id": str(uuid.uuid4()), "name": "Taco", "quantity": 1}],
            "restaurant_id": None,
        },
    )
    assert saved.status_code == 200, saved.text
    prof = await client.patch(
        "/api/v1/auth/guest/profile",
        json={
            "name": "Invitado WA",
            "phone": "4121234567",
            "cart_token": token,
            "whatsapp_opt_in": True,
        },
        headers=_headers(guest_token),
    )
    assert prof.status_code == 200, prof.text
    cart = await db_session.scalar(
        select(AnonymousCart).where(AnonymousCart.token == token)
    )
    assert cart is not None
    assert cart.user_id == uuid.UUID(guest_id)
    assert cart.whatsapp_opt_in is True
    assert cart.phone == "4121234567"


async def test_order_conversion_deletes_anonymous_cart(client, db_session):
    owner_token = await _register(client, "Owner Pedido", "owner-pedido@test.com")
    customer_token = await _register(
        client, "Cliente Pedido", "cliente-pedido@test.com"
    )
    owner_id = decode_access_token(owner_token)["sub"]
    rid = uuid.uuid4()
    restaurant = Restaurant(
        id=rid,
        name="Resto Conversión",
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=rid,
        name="Platillo",
        price=Decimal("50.00"),
        preparation_time_min=5,
        is_available=True,
    )
    db_session.add_all([restaurant, item])
    await db_session.commit()
    cart_token = str(uuid.uuid4())
    cart = AnonymousCart(
        token=cart_token,
        payload=[{"menu_item_id": str(item.id), "quantity": 1, "name": "Platillo"}],
        restaurant_id=rid,
    )
    db_session.add(cart)
    await db_session.commit()
    created = await client.post(
        "/api/v1/orders",
        json={
            "restaurant_id": str(rid),
            "items": [{"menu_item_id": str(item.id), "quantity": 1}],
            "delivery_address": "Calle Prueba 123",
            "delivery_location": {"lat": 20.64, "lng": -100.99},
            "payment_method": "cash",
            "cart_token": cart_token,
        },
        headers=_headers(customer_token),
    )
    assert created.status_code == 201, created.text
    remaining = await db_session.scalar(
        select(AnonymousCart).where(AnonymousCart.token == cart_token)
    )
    assert remaining is None


async def test_whatsapp_cart_reminder_template_payload(client, db_session, monkeypatch):
    await set_setting(db_session, "WHATSAPP_VERIFICATION_MODE", "meta")
    await set_setting(db_session, "WHATSAPP_API_TOKEN", "token-test")
    await set_setting(db_session, "WHATSAPP_PHONE_NUMBER_ID", "123456")
    await set_setting(db_session, "WHATSAPP_TEMPLATE_LANG", "es_MX")
    await set_setting(db_session, "WHATSAPP_CART_REMINDER_ENABLED", "true")
    await set_setting(
        db_session, "WHATSAPP_CART_REMINDER_TEMPLATE", "recordatorio_carrito"
    )
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"messages": [{"id": "wamid.test"}]}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr(whatsapp_service.httpx, "AsyncClient", FakeClient)
    message_id = await whatsapp_service.send_cart_reminder(
        db_session,
        "4121234567",
        "Ana",
        "Taquería WA",
        "https://tupedidojr.com/web/cart?carrito=abc",
    )
    assert message_id == "wamid.test"
    payload = captured["json"]
    assert payload["to"] == "524121234567"
    template = payload["template"]
    assert template["name"] == "recordatorio_carrito"
    params = template["components"][0]["parameters"]
    assert [p["text"] for p in params] == [
        "Ana",
        "Taquería WA",
        "https://tupedidojr.com/web/cart?carrito=abc",
    ]
