"""Carrito anónimo persistente, captura de contacto y fusión de carritos."""
import uuid
from datetime import date, timedelta

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.anonymous_cart import AnonymousCart
from app.models.phone_verification import PhoneVerification
from app.models.restaurant import Restaurant


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _item(menu_item_id: str, quantity: int = 1, name: str = "Producto") -> dict:
    return {
        "menu_item_id": menu_item_id,
        "quantity": quantity,
        "name": name,
        "option_ids": [],
    }


async def test_anonymous_cart_roundtrip_and_delete(client):
    token = str(uuid.uuid4())
    items = [_item(str(uuid.uuid4()), 2, "Taco")]

    empty = await client.get(f"/api/v1/cart/anonymous/{token}")
    assert empty.status_code == 200
    assert empty.json() == {"items": [], "restaurant_id": None}

    saved = await client.put(
        f"/api/v1/cart/anonymous/{token}",
        json={"items": items, "restaurant_id": None},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["items"] == items

    loaded = await client.get(f"/api/v1/cart/anonymous/{token}")
    assert loaded.status_code == 200
    assert loaded.json()["items"] == items

    cleared = await client.delete(f"/api/v1/cart/anonymous/{token}")
    assert cleared.status_code == 204
    after = await client.get(f"/api/v1/cart/anonymous/{token}")
    assert after.json()["items"] == []


async def test_guest_claims_anonymous_cart_and_captures_verified_phone(
    client, db_session
):
    guest = await client.post("/api/v1/auth/guest", json={})
    assert guest.status_code == 201, guest.text
    guest_token = guest.json()["access_token"]
    guest_id = uuid.UUID(decode_access_token(guest_token)["sub"])
    headers = _headers(guest_token)

    cart_token = str(uuid.uuid4())
    items = [_item(str(uuid.uuid4()), 1, "Taco")]
    put = await client.put(
        f"/api/v1/cart/anonymous/{cart_token}",
        json={"items": items, "restaurant_id": None},
    )
    assert put.status_code == 200, put.text

    claim = await client.post(
        f"/api/v1/cart/anonymous/{cart_token}/claim", headers=headers
    )
    assert claim.status_code == 200, claim.text
    assert claim.json()["claimed"] is True
    assert claim.json()["items"] == items

    profile_cart = await client.get("/api/v1/profile/cart", headers=headers)
    assert profile_cart.status_code == 200
    assert profile_cart.json()["items"] == items

    # Los cambios posteriores del invitado mantienen sincronizado el carrito anónimo.
    updated = [_item(items[0]["menu_item_id"], 3, "Taco")]
    put_profile = await client.put(
        "/api/v1/profile/cart",
        json={"items": updated, "restaurant_id": None, "cart_token": cart_token},
        headers=headers,
    )
    assert put_profile.status_code == 200, put_profile.text
    anon_after = await client.get(f"/api/v1/cart/anonymous/{cart_token}")
    assert anon_after.json()["items"] == updated

    # Al capturar el teléfono en checkout queda asociado al carrito.
    phone = "4121234567"
    profile = await client.patch(
        "/api/v1/auth/guest/profile",
        json={
            "name": "Cliente Invitado",
            "phone": phone,
            "cart_token": cart_token,
            "address": "Calle Principal 123",
        },
        headers=headers,
    )
    assert profile.status_code == 200, profile.text
    cart_row = await db_session.scalar(
        select(AnonymousCart).where(AnonymousCart.token == cart_token)
    )
    assert cart_row is not None
    assert cart_row.user_id == guest_id
    assert cart_row.phone == phone
    assert cart_row.phone_verified is False

    # Al verificar el código de WhatsApp se marca el teléfono del carrito.
    start = await client.post(
        "/api/v1/verification/whatsapp/start",
        json={"phone": phone},
        headers=headers,
    )
    assert start.status_code == 202, start.text
    verification = await db_session.scalar(
        select(PhoneVerification).order_by(PhoneVerification.created_at.desc())
    )
    confirm = await client.post(
        "/api/v1/verification/whatsapp/confirm",
        json={"phone": phone, "code": verification.code_plain},
        headers=headers,
    )
    assert confirm.status_code == 200, confirm.text
    await db_session.refresh(cart_row)
    assert cart_row.phone_verified is True


async def test_claim_merges_items_from_same_business(client, db_session):
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner Carrito",
            "email": "cart-owner@test.com",
            "password": "pass1234",
        },
    )
    owner_id = uuid.UUID(decode_access_token(owner.json()["access_token"])["sub"])
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Negocio Carrito",
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.commit()

    user = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cliente Carrito",
            "email": "cart-client@test.com",
            "password": "pass1234",
        },
    )
    user_token = user.json()["access_token"]
    user_id = uuid.UUID(decode_access_token(user_token)["sub"])
    headers = _headers(user_token)

    item_id = str(uuid.uuid4())
    second_item_id = str(uuid.uuid4())
    await client.put(
        "/api/v1/profile/cart",
        json={
            "items": [_item(item_id, 1, "Taco")],
            "restaurant_id": str(restaurant.id),
        },
        headers=headers,
    )

    cart_token = str(uuid.uuid4())
    anon_items = [
        _item(item_id, 2, "Taco"),
        _item(second_item_id, 1, "Refresco"),
    ]
    await client.put(
        f"/api/v1/cart/anonymous/{cart_token}",
        json={"items": anon_items, "restaurant_id": str(restaurant.id)},
    )

    claim = await client.post(
        f"/api/v1/cart/anonymous/{cart_token}/claim", headers=headers
    )
    assert claim.status_code == 200, claim.text
    claimed = claim.json()
    assert claimed["restaurant_id"] == str(restaurant.id)
    quantities = {row["menu_item_id"]: row["quantity"] for row in claimed["items"]}
    assert quantities == {item_id: 3, second_item_id: 1}

    saved_anon = await db_session.scalar(
        select(AnonymousCart).where(AnonymousCart.token == cart_token)
    )
    assert saved_anon.user_id == user_id
    assert len(saved_anon.payload) == 2
