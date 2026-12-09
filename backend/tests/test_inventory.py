"""Inventario opcional por negocio."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.menu_item import MenuItem
from app.models.menu_item_stock_movement import MenuItemStockMovement
from app.models.order import Order
from app.models.restaurant import Restaurant


@pytest.fixture
async def owner_token(client):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": "Dueño Inventario", "email": "inventory-owner@test.com", "password": "pass1234"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


@pytest.fixture
async def customer_token(client):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": "Cliente Inventario", "email": "inventory-customer@test.com", "password": "pass1234"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


async def _shop(db_session, owner_token, *, enabled: bool, stock: int | None, external_sku=None):
    owner_id = decode_access_token(owner_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Tienda Inventario",
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_radius_m=5000,
        inventory_enabled=enabled,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Producto",
        price=50,
        is_available=True,
        stock_quantity=stock,
        low_stock_threshold=1,
        external_sku=external_sku,
    )
    db_session.add_all([restaurant, item])
    await db_session.commit()
    await db_session.refresh(restaurant)
    await db_session.refresh(item)
    return restaurant, item


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


async def _order(client, token, restaurant, item, quantity=1):
    return await client.post(
        "/api/v1/orders",
        headers=_headers(token),
        json={
            "restaurant_id": str(restaurant.id),
            "items": [{"menu_item_id": str(item.id), "quantity": quantity}],
            "delivery_address": "Calle 1",
            "delivery_location": {"lat": 19.43, "lng": -99.13},
            "payment_method": "cash",
        },
    )


class TestInventory:
    async def test_disabled_ignores_stock(
        self, client, db_session, owner_token, customer_token,
    ):
        restaurant, item = await _shop(
            db_session, owner_token, enabled=False, stock=1
        )
        resp = await _order(client, customer_token, restaurant, item, quantity=2)
        assert resp.status_code == 201, resp.text
        await db_session.refresh(item)
        assert item.stock_quantity == 1

    async def test_enabled_decrements_stock(
        self, client, db_session, owner_token, customer_token,
    ):
        restaurant, item = await _shop(
            db_session, owner_token, enabled=True, stock=5
        )
        resp = await _order(client, customer_token, restaurant, item, quantity=2)
        assert resp.status_code == 201, resp.text
        await db_session.refresh(item)
        assert item.stock_quantity == 3
        movement = await db_session.scalar(
            select(MenuItemStockMovement).where(
                MenuItemStockMovement.menu_item_id == item.id,
                MenuItemStockMovement.reason == "order",
            )
        )
        assert movement is not None
        assert movement.delta == -2

    async def test_insufficient_stock_rejects_order(
        self, client, db_session, owner_token, customer_token,
    ):
        restaurant, item = await _shop(
            db_session, owner_token, enabled=True, stock=1
        )
        resp = await _order(client, customer_token, restaurant, item, quantity=2)
        assert resp.status_code == 409
        await db_session.refresh(item)
        assert item.stock_quantity == 1
        orders = await db_session.scalar(
            select(Order).where(Order.restaurant_id == restaurant.id)
        )
        assert orders is None

    async def test_cancel_restores_stock(
        self, client, db_session, owner_token, customer_token,
    ):
        restaurant, item = await _shop(
            db_session, owner_token, enabled=True, stock=5
        )
        created = await _order(client, customer_token, restaurant, item, quantity=2)
        assert created.status_code == 201, created.text
        order_id = created.json()["id"]
        cancelled = await client.post(
            f"/api/v1/orders/{order_id}/cancel",
            headers=_headers(customer_token),
            json={"reason": "Prueba"},
        )
        assert cancelled.status_code == 200, cancelled.text
        await db_session.refresh(item)
        assert item.stock_quantity == 5
        cancel_movement = await db_session.scalar(
            select(MenuItemStockMovement).where(
                MenuItemStockMovement.order_id == uuid.UUID(order_id),
                MenuItemStockMovement.reason == "cancel",
            )
        )
        assert cancel_movement is not None
        assert cancel_movement.delta == 2

    async def test_beka_items_are_not_decremented(
        self, client, db_session, owner_token, customer_token,
    ):
        restaurant, item = await _shop(
            db_session, owner_token, enabled=True, stock=1, external_sku="BEKA1"
        )
        resp = await _order(client, customer_token, restaurant, item, quantity=2)
        assert resp.status_code == 201, resp.text
        await db_session.refresh(item)
        assert item.stock_quantity == 1

    async def test_manual_stock_adjustment_records_movement(
        self, client, db_session, owner_token,
    ):
        restaurant, item = await _shop(
            db_session, owner_token, enabled=True, stock=5
        )
        resp = await client.patch(
            f"/api/v1/restaurants/{restaurant.id}/menu/{item.id}",
            headers=_headers(owner_token),
            json={"stock_quantity": 12, "low_stock_threshold": 3},
        )
        assert resp.status_code == 200, resp.text
        await db_session.refresh(item)
        assert item.stock_quantity == 12
        movement = await db_session.scalar(
            select(MenuItemStockMovement).where(
                MenuItemStockMovement.menu_item_id == item.id,
                MenuItemStockMovement.reason == "adjustment",
            )
        )
        assert movement is not None
        assert movement.delta == 7
