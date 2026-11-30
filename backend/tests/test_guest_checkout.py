"""Clientes invitados, verificación por WhatsApp y cargo por servicio."""
import uuid
from datetime import date, timedelta

from httpx import AsyncClient
from sqlalchemy import select

from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.phone_verification import PhoneVerification
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seed_restaurant(db_session, owner_token: str):
    from app.core.security import decode_access_token

    owner_id = decode_access_token(owner_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Invitados Resto",
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        rating=4.0,
        delivery_radius_m=5000,
        delivery_fee=15.00,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Taco",
        price=50.00,
        preparation_time_min=5,
        is_available=True,
    )
    db_session.add_all([restaurant, item])
    await db_session.commit()
    return restaurant, item


async def _guest_token(client: AsyncClient) -> str:
    resp = await client.post("/api/v1/auth/guest", json={})
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


async def test_guest_profile_and_order_requires_whatsapp(
    client: AsyncClient, db_session
):
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner",
            "email": "guest-owner@test.com",
            "password": "pass1234",
        },
    )
    restaurant, item = await _seed_restaurant(
        db_session, owner.json()["access_token"]
    )
    guest = await _guest_token(client)
    body = {
        "restaurant_id": str(restaurant.id),
        "items": [{"menu_item_id": str(item.id), "quantity": 1}],
        "delivery_address": "Calle Principal 123",
        "delivery_location": {"lat": 19.44, "lng": -99.14},
    }

    blocked = await client.post(
        "/api/v1/orders", json=body, headers=_headers(guest)
    )
    assert blocked.status_code == 403
    assert "WhatsApp" in blocked.json()["detail"]

    profile = await client.patch(
        "/api/v1/auth/guest/profile",
        json={
            "name": "Cliente Invitado",
            "phone": "4121234567",
            "address": "Calle Principal 123",
        },
        headers=_headers(guest),
    )
    assert profile.status_code == 200, profile.text
    assert profile.json()["name"] == "Cliente Invitado"
    assert profile.json()["phone"] == "4121234567"
    assert profile.json()["is_guest"] is True

    start = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": "4121234567"},
        headers=_headers(guest),
    )
    assert start.status_code == 202, start.text
    assert start.json()["manual"] is True

    record = await db_session.scalar(
        select(PhoneVerification).order_by(
            PhoneVerification.created_at.desc()
        )
    )
    assert record is not None
    assert record.code_plain
    confirm = await client.post(
        "/api/v1/verification/whatsapp/confirm",
        json={"phone": "4121234567", "code": record.code_plain},
        headers=_headers(guest),
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["phone_verified"] is True

    created = await client.post(
        "/api/v1/orders", json=body, headers=_headers(guest)
    )
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["flat_usage_fee"] == "6.00"

    active = await client.get(
        "/api/v1/orders/active", headers=_headers(guest)
    )
    assert active.status_code == 200, active.text
    active_rows = active.json()
    assert any(row["id"] == data["id"] for row in active_rows)
    assert active_rows[0]["restaurant_name"] == "Invitados Resto"
    assert active_rows[0]["status"] == "pending"

    order = await db_session.get(Order, uuid.UUID(data["id"]))
    assert order.guest_service_fee == 1
    assert order.flat_usage_fee == 6


async def test_registered_user_keeps_five_fee(
    client: AsyncClient, db_session
):
    await set_setting(db_session, "APP_FLAT_USAGE_FEE", "5")
    await set_setting(db_session, "APP_GUEST_SERVICE_FEE", "1")
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner 5",
            "email": "guest-owner5@test.com",
            "password": "pass1234",
        },
    )
    restaurant, item = await _seed_restaurant(
        db_session, owner.json()["access_token"]
    )
    customer = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cliente",
            "email": "guest-customer5@test.com",
            "password": "pass1234",
        },
    )
    created = await client.post(
        "/api/v1/orders",
        json={
            "restaurant_id": str(restaurant.id),
            "items": [{"menu_item_id": str(item.id), "quantity": 1}],
            "delivery_address": "Calle Principal 123",
            "delivery_location": {"lat": 19.44, "lng": -99.14},
        },
        headers=_headers(customer.json()["access_token"]),
    )
    assert created.status_code == 201, created.text
    assert created.json()["flat_usage_fee"] == "5.00"


async def test_admin_manual_whatsapp_codes(client: AsyncClient, db_session):
    admin = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Admin WhatsApp",
            "email": "guest-admin-wa@test.com",
            "password": "pass1234",
        },
    )
    admin_token = admin.json()["access_token"]
    admin_user = await db_session.scalar(
        select(User).where(User.email == "guest-admin-wa@test.com")
    )
    admin_user.is_superuser = True
    await db_session.commit()

    guest = await _guest_token(client)
    await client.patch(
        "/api/v1/auth/guest/profile",
        json={"name": "Invitado WA", "phone": "4121234599"},
        headers=_headers(guest),
    )
    start = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": "4121234599"},
        headers=_headers(guest),
    )
    assert start.status_code == 202, start.text

    listing = await client.get(
        "/api/v1/admin/phone-verifications",
        headers=_headers(admin_token),
    )
    assert listing.status_code == 200, listing.text
    rows = listing.json()
    row = next(item for item in rows if item["phone"] == "4121234599")
    assert row["code"]

    sent = await client.post(
        f"/api/v1/admin/phone-verifications/{row['id']}/sent",
        headers=_headers(admin_token),
    )
    assert sent.status_code == 200, sent.text
    assert sent.json()["status"] == "sent"


async def test_guest_can_claim_account(client: AsyncClient, db_session):
    guest = await _guest_token(client)
    await client.patch(
        "/api/v1/auth/guest/profile",
        json={"name": "Invitado Claim", "phone": "4121234588"},
        headers=_headers(guest),
    )
    start = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": "4121234588"},
        headers=_headers(guest),
    )
    assert start.status_code == 202
    record = await db_session.scalar(
        select(PhoneVerification)
        .where(PhoneVerification.phone == "4121234588")
        .order_by(PhoneVerification.created_at.desc())
    )
    confirm = await client.post(
        "/api/v1/verification/whatsapp/confirm",
        json={"phone": "4121234588", "code": record.code_plain},
        headers=_headers(guest),
    )
    assert confirm.status_code == 200, confirm.text

    claim = await client.post(
        "/api/v1/auth/guest/claim",
        json={
            "name": "Cliente Claim",
            "email": "guest-claim@test.com",
            "password": "pass1234",
        },
        headers=_headers(guest),
    )
    assert claim.status_code == 200, claim.text
    assert claim.json()["is_guest"] is False

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "guest-claim@test.com", "password": "pass1234"},
    )
    assert login.status_code == 200, login.text
    assert login.json()["is_guest"] is False


async def test_returning_guest_resumes_history_by_phone(
    client: AsyncClient, db_session
):
    first = await _guest_token(client)
    await client.patch(
        "/api/v1/auth/guest/profile",
        json={"name": "Invitado Primero", "phone": "4121234577"},
        headers=_headers(first),
    )
    start = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": "4121234577"},
        headers=_headers(first),
    )
    assert start.status_code == 202
    record = await db_session.scalar(
        select(PhoneVerification)
        .where(PhoneVerification.phone == "4121234577")
        .order_by(PhoneVerification.created_at.desc())
    )
    ok = await client.post(
        "/api/v1/verification/whatsapp/confirm",
        json={"phone": "4121234577", "code": record.code_plain},
        headers=_headers(first),
    )
    assert ok.status_code == 200
    me_first = await client.get("/api/v1/auth/me", headers=_headers(first))
    first_id = me_first.json()["id"]

    second = await _guest_token(client)
    await client.patch(
        "/api/v1/auth/guest/profile",
        json={"name": "Invitado Segundo", "phone": "4121234577"},
        headers=_headers(second),
    )
    start2 = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": "4121234577"},
        headers=_headers(second),
    )
    assert start2.status_code == 202
    record2 = await db_session.scalar(
        select(PhoneVerification)
        .where(PhoneVerification.phone == "4121234577")
        .order_by(PhoneVerification.created_at.desc())
    )
    confirm2 = await client.post(
        "/api/v1/verification/whatsapp/confirm",
        json={"phone": "4121234577", "code": record2.code_plain},
        headers=_headers(second),
    )
    assert confirm2.status_code == 200, confirm2.text
    data = confirm2.json()
    assert data["switched"] is True
    assert data["access_token"]

    me = await client.get(
        "/api/v1/auth/me",
        headers=_headers(data["access_token"]),
    )
    assert me.status_code == 200
    assert me.json()["id"] == first_id
    assert me.json()["name"] == "Invitado Primero"


async def test_guest_registers_with_same_phone_keeps_history(
    client: AsyncClient, db_session
):
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner Merge",
            "email": "guest-merge-owner@test.com",
            "password": "pass1234",
        },
    )
    restaurant, item = await _seed_restaurant(
        db_session, owner.json()["access_token"]
    )
    guest_token = await _guest_token(client)
    phone = "4121234566"
    await client.patch(
        "/api/v1/auth/guest/profile",
        json={"name": "Invitado Merge", "phone": phone},
        headers=_headers(guest_token),
    )
    start = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": phone},
        headers=_headers(guest_token),
    )
    assert start.status_code == 202
    record = await db_session.scalar(
        select(PhoneVerification)
        .where(PhoneVerification.phone == phone)
        .order_by(PhoneVerification.created_at.desc())
    )
    confirm = await client.post(
        "/api/v1/verification/whatsapp/confirm",
        json={"phone": phone, "code": record.code_plain},
        headers=_headers(guest_token),
    )
    assert confirm.status_code == 200, confirm.text

    created = await client.post(
        "/api/v1/orders",
        json={
            "restaurant_id": str(restaurant.id),
            "items": [{"menu_item_id": str(item.id), "quantity": 1}],
            "delivery_address": "Calle Principal 123",
            "delivery_location": {"lat": 19.44, "lng": -99.14},
        },
        headers=_headers(guest_token),
    )
    assert created.status_code == 201, created.text
    guest = await db_session.scalar(
        select(User).where(User.email.like("invitado+%@guest.tupedidojr.com"))
        .order_by(User.created_at.desc())
    )
    guest_id = guest.id
    order_id = uuid.UUID(created.json()["id"])

    registered = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cliente Merge",
            "email": "guest-merge@test.com",
            "phone": phone,
            "password": "pass1234",
        },
    )
    assert registered.status_code == 201, registered.text
    data = registered.json()
    assert data["is_guest"] is False
    assert data["phone_verified"] is True

    me = await client.get(
        "/api/v1/auth/me", headers=_headers(data["access_token"])
    )
    assert me.status_code == 200
    assert me.json()["id"] == str(guest_id)
    assert me.json()["is_guest"] is False

    order = await db_session.get(Order, order_id)
    assert order.user_id == guest_id


async def test_manual_code_notifies_admin(
    client: AsyncClient, db_session, monkeypatch
):
    from app.services import push_service

    calls = []
    monkeypatch.setattr(
        push_service,
        "schedule_admin_phone_verification",
        lambda verification_id: calls.append(verification_id),
    )
    guest = await _guest_token(client)
    phone = "4121234555"
    await client.patch(
        "/api/v1/auth/guest/profile",
        json={"name": "Invitado Aviso", "phone": phone},
        headers=_headers(guest),
    )
    start = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": phone},
        headers=_headers(guest),
    )
    assert start.status_code == 202, start.text
    assert calls


async def test_guest_email_is_skipped():
    from app.services.email_service import send_email

    sent, detail = await send_email(
        None,
        "invitado+abc123@guest.tupedidojr.com",
        "Prueba",
        "<p>No debe enviarse</p>",
    )
    assert sent is False
    assert "invitado" in detail.lower()


async def test_public_business_counts(client: AsyncClient, db_session):
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner Counts",
            "email": "guest-counts-owner@test.com",
            "password": "pass1234",
        },
    )
    owner_id = owner.json()["access_token"]
    from app.core.security import decode_access_token

    uid = decode_access_token(owner_id)["sub"]
    types = ("restaurant", "store", "services", "rental")
    for index, business_type in enumerate(types):
        db_session.add(
            Restaurant(
                id=uuid.uuid4(),
                name=f"Conteo {business_type}",
                owner_id=uid,
                location="SRID=4326;POINT(-99.13 19.43)",
                address="Calle 1",
                business_type=business_type,
                status="active",
                affiliation_expires_at=date.today() + timedelta(days=30),
            )
        )
    await db_session.commit()

    resp = await client.get("/api/v1/restaurants/counts")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    for business_type in types:
        assert data[business_type] >= 1
