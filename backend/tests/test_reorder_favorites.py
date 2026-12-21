"""Volver a pedir con menú actual y negocios favoritos."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.favorite_restaurant import FavoriteRestaurant
from app.models.menu_item import MenuItem
from app.models.menu_option import MenuOption, MenuOptionGroup
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.order_item_option import OrderItemOption
from app.models.restaurant import Restaurant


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
    owner_token = await _register(client, "Owner Reorder", "owner-reorder@test.com")
    customer_token = await _register(
        client, "Cliente Reorder", "cliente-reorder@test.com"
    )
    other_token = await _register(
        client, "Otro Reorder", "otro-reorder@test.com"
    )
    owner_id = decode_access_token(owner_token)["sub"]
    customer_id = decode_access_token(customer_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Resto Reorder",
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
    await db_session.flush()
    item_ok = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Platillo Actual",
        price=Decimal("70.00"),
        preparation_time_min=5,
        is_available=True,
    )
    item_gone = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Platillo Agotado",
        price=Decimal("30.00"),
        preparation_time_min=5,
        is_available=False,
    )
    db_session.add_all([item_ok, item_gone])
    await db_session.flush()
    group = MenuOptionGroup(
        id=uuid.uuid4(),
        menu_item_id=item_ok.id,
        name="Salsa",
        selection_type="single",
        pricing_mode="delta",
        is_required=True,
        min_selections=1,
        max_selections=1,
    )
    db_session.add(group)
    await db_session.flush()
    option = MenuOption(
        id=uuid.uuid4(),
        group_id=group.id,
        name="Salsa verde actual",
        price_delta=Decimal("15.00"),
        is_available=True,
    )
    db_session.add(option)
    order = Order(
        user_id=uuid.UUID(customer_id),
        restaurant_id=restaurant.id,
        status="delivered",
        subtotal=Decimal("120.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("150.00"),
        delivery_address="Calle 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="paid",
        delivery_mode="platform",
        fulfillment_type="delivery",
        placed_at=datetime.now(timezone.utc) - timedelta(days=1),
        delivered_at=datetime.now(timezone.utc) - timedelta(hours=20),
    )
    db_session.add(order)
    await db_session.flush()
    order_ok = OrderItem(
        order_id=order.id,
        menu_item_id=item_ok.id,
        name=item_ok.name,
        quantity=2,
        unit_price=Decimal("40.00"),
        subtotal=Decimal("80.00"),
    )
    order_gone = OrderItem(
        order_id=order.id,
        menu_item_id=item_gone.id,
        name=item_gone.name,
        quantity=1,
        unit_price=Decimal("30.00"),
        subtotal=Decimal("30.00"),
    )
    db_session.add_all([order_ok, order_gone])
    await db_session.flush()
    db_session.add(
        OrderItemOption(
            order_item_id=order_ok.id,
            option_id=option.id,
            group_name="Salsa",
            name="Salsa vieja",
            price_delta=Decimal("5.00"),
            portion=Decimal("1.0"),
        )
    )
    await db_session.commit()
    return customer_token, other_token, customer_id, restaurant, order, option


async def test_reorder_uses_current_menu_prices_and_reports_unavailable(
    client, db_session
):
    token, other_token, _customer_id, restaurant, order, _option = await _setup(
        client, db_session
    )
    resp = await client.post(
        f"/api/v1/orders/{order.id}/reorder", headers=_headers(token)
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["restaurant_id"] == str(restaurant.id)
    assert data["restaurant_name"] == "Resto Reorder"
    assert len(data["items"]) == 1
    assert len(data["unavailable_items"]) == 1
    assert data["unavailable_items"][0]["name"] == "Platillo Agotado"
    assert data["all_unavailable"] is False
    item = data["items"][0]
    assert item["menu_item_id"]
    assert item["name"] == "Platillo Actual"
    # Precio actual: 70 + opción actual 15 = 85 (no el histórico 40/45).
    assert item["price"] == 85.0
    assert item["base_price"] == 85.0
    assert item["quantity"] == 2
    assert item["option_names"] == ["Salsa: Salsa verde actual"]
    assert item["option_ids"]
    assert item["line_key"].startswith(item["menu_item_id"])

    forbidden = await client.post(
        f"/api/v1/orders/{order.id}/reorder", headers=_headers(other_token)
    )
    assert forbidden.status_code == 403


async def test_reorder_blocks_closed_business_and_non_delivered(
    client, db_session
):
    token, _other, _customer_id, restaurant, order, _option = await _setup(
        client, db_session
    )
    restaurant.is_open = False
    await db_session.commit()
    closed = await client.post(
        f"/api/v1/orders/{order.id}/reorder", headers=_headers(token)
    )
    assert closed.status_code == 400
    assert "no está recibiendo pedidos" in closed.json()["detail"]

    restaurant.is_open = True
    order.status = "pending"
    await db_session.commit()
    not_delivered = await client.post(
        f"/api/v1/orders/{order.id}/reorder", headers=_headers(token)
    )
    assert not_delivered.status_code == 400


async def test_reorder_all_unavailable_returns_empty(client, db_session):
    token, _other, _customer_id, _restaurant, order, _option = await _setup(
        client, db_session
    )
    items = list(
        (
            await db_session.execute(
                select(OrderItem).where(OrderItem.order_id == order.id)
            )
        ).scalars().all()
    )
    for item in items:
        if item.menu_item_id:
            menu = await db_session.get(MenuItem, item.menu_item_id)
            if menu:
                menu.is_available = False
    await db_session.commit()
    resp = await client.post(
        f"/api/v1/orders/{order.id}/reorder", headers=_headers(token)
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["items"] == []
    assert data["all_unavailable"] is True
    assert len(data["unavailable_items"]) == 2


async def test_favorites_add_list_remove_and_guest_denied(client, db_session):
    token, _other, customer_id, restaurant, _order, _option = await _setup(
        client, db_session
    )
    added = await client.post(
        f"/api/v1/profile/favorites/{restaurant.id}",
        headers=_headers(token),
    )
    assert added.status_code == 200, added.text
    assert added.json()["favorite"] is True
    # Idempotente
    again = await client.post(
        f"/api/v1/profile/favorites/{restaurant.id}",
        headers=_headers(token),
    )
    assert again.status_code == 200
    rows = list(
        (
            await db_session.execute(
                select(FavoriteRestaurant).where(
                    FavoriteRestaurant.user_id
                    == uuid.UUID(customer_id)
                )
            )
        ).scalars().all()
    )
    assert len(rows) == 1

    listed = await client.get(
        "/api/v1/profile/favorites", headers=_headers(token)
    )
    assert listed.status_code == 200, listed.text
    data = listed.json()
    assert len(data) == 1
    assert data[0]["id"] == str(restaurant.id)
    assert data[0]["name"] == "Resto Reorder"
    assert data[0]["is_favorite"] is True

    removed = await client.delete(
        f"/api/v1/profile/favorites/{restaurant.id}",
        headers=_headers(token),
    )
    assert removed.status_code == 200
    assert removed.json()["favorite"] is False
    listed_after = await client.get(
        "/api/v1/profile/favorites", headers=_headers(token)
    )
    assert listed_after.json() == []

    guest = await client.post("/api/v1/auth/guest", json={})
    guest_token = guest.json()["access_token"]
    denied = await client.post(
        f"/api/v1/profile/favorites/{restaurant.id}",
        headers=_headers(guest_token),
    )
    assert denied.status_code == 403
