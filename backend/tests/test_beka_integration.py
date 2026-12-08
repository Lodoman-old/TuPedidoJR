"""Pruebas de la integración BEKA (Beka Nice!)."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.integration_business import IntegrationBusiness
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.setting import Setting
from app.models.shipment import Shipment
from app.models.user import User
from app.services import beka_service

API_KEY = beka_service.DEFAULT_API_KEY
HEADERS = {"X-Api-Key": API_KEY}


@pytest.fixture
async def beka_restaurant(db_session):
    owner = User(
        name="Beka Nice!",
        email="beka-owner@test.com",
        password_hash="x",
        is_active=True,
        is_guest=False,
    )
    db_session.add(owner)
    await db_session.flush()
    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=owner.id,
        name="Beka Nice!",
        slug="beka-nice",
        business_type="store",
        delivery_mode="platform",
        delivery_enabled=True,
        catalog_enabled=True,
        status="active",
        public_page_enabled=True,
        is_open=True,
        location="SRID=4326;POINT(-100.995 20.643)",
        address="Beka Nice!, Juventino Rosas",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.commit()
    await db_session.refresh(restaurant)
    return restaurant


async def _catalog(client, negocio_id, items, reemplazar=False):
    return await client.put(
        "/api/integracion/catalogo",
        headers=HEADERS,
        json={
            "negocio_id": str(negocio_id),
            "reemplazar": reemplazar,
            "items": items,
        },
    )


class TestBekaAuth:
    async def test_missing_api_key_is_401(self, client):
        resp = await client.put(
            "/api/integracion/catalogo",
            json={"negocio_id": str(uuid.uuid4()), "reemplazar": False, "items": []},
        )
        assert resp.status_code == 401

    async def test_wrong_api_key_is_401(self, client):
        resp = await client.put(
            "/api/integracion/catalogo",
            headers={"X-Api-Key": "wrong"},
            json={"negocio_id": str(uuid.uuid4()), "reemplazar": False, "items": []},
        )
        assert resp.status_code == 401


class TestBekaCatalog:
    async def test_catalog_upsert_and_replace(
        self, client, db_session, beka_restaurant,
    ):
        restaurant_id = beka_restaurant.id
        negocio_id = uuid.uuid4()
        items = [
            {
                "sku": "TEST1",
                "nombre": "Playera · M",
                "precio": 199.90,
                "imagen": "https://example.com/playera.jpg",
                "availability_status": "in_stock",
                "lead_time_days": 0,
            },
            {
                "sku": "TEST2",
                "nombre": "Gorra bajo pedido",
                "precio": 120,
                "imagen": None,
                "availability_status": "preorder",
                "lead_time_days": 5,
            },
            {
                "sku": "TEST3",
                "nombre": "Taza agotada",
                "precio": 90,
                "imagen": None,
                "availability_status": "out_of_stock",
                "lead_time_days": 0,
            },
        ]
        resp = await _catalog(client, negocio_id, items)
        assert resp.status_code == 200, resp.text
        data = resp.json()["items"]
        assert {row["sku"] for row in data} == {"TEST1", "TEST2", "TEST3"}
        assert all(row["menu_item_id"] for row in data)
        assert any(row["availability_status"] == "preorder" for row in data)

        rows = {
            row.external_sku: row
            for row in (
                await db_session.execute(
                    select(MenuItem).where(
                        MenuItem.restaurant_id == restaurant_id
                    )
                )
            )
            .scalars()
            .all()
        }
        assert rows["TEST1"].price == Decimal("199.90")
        assert rows["TEST1"].is_available is True
        assert rows["TEST1"].image_url == "https://example.com/playera.jpg"
        assert rows["TEST2"].is_available is True
        assert rows["TEST2"].price_note == "Bajo pedido · 5 días"
        assert rows["TEST3"].is_available is False
        assert rows["TEST3"].availability_status == "out_of_stock"

        mapping = await db_session.scalar(
            select(IntegrationBusiness).where(
                IntegrationBusiness.external_id == str(negocio_id)
            )
        )
        assert mapping is not None
        assert str(mapping.restaurant_id) == str(restaurant_id)

        # Reemplazo: TEST1 se actualiza y conserva imagen al enviar null.
        resp = await _catalog(
            client,
            negocio_id,
            [
                {
                    "sku": "TEST1",
                    "nombre": "Playera · L",
                    "precio": 210,
                    "imagen": None,
                    "availability_status": "in_stock",
                    "lead_time_days": 0,
                }
            ],
            reemplazar=True,
        )
        assert resp.status_code == 200, resp.text
        db_session.expire_all()

        updated = await db_session.scalar(
            select(MenuItem).where(
                MenuItem.restaurant_id == restaurant_id,
                MenuItem.external_sku == "TEST1",
            )
        )
        assert updated.name == "Playera · L"
        assert updated.price == Decimal("210.00")
        assert updated.image_url == "https://example.com/playera.jpg"

        missing = await db_session.scalar(
            select(MenuItem).where(
                MenuItem.restaurant_id == restaurant_id,
                MenuItem.external_sku == "TEST2",
            )
        )
        assert missing.is_available is False
        assert missing.availability_status == "out_of_stock"

    async def test_unknown_business_requires_explicit_link(
        self, client, db_session, beka_restaurant,
    ):
        first = await _catalog(client, uuid.uuid4(), [])
        assert first.status_code == 200, first.text

        unknown = uuid.uuid4()
        second = await _catalog(client, unknown, [])
        assert second.status_code == 409

        linked = await client.put(
            f"/api/integracion/negocios/{unknown}",
            headers=HEADERS,
            json={"restaurant_id": str(beka_restaurant.id)},
        )
        assert linked.status_code == 200, linked.text
        assert linked.json()["restaurant_id"] == str(beka_restaurant.id)

        again = await _catalog(client, unknown, [])
        assert again.status_code == 200, again.text


class TestBekaShipments:
    async def test_shipment_charges_only_shipping_and_commission(
        self, client, db_session, beka_restaurant, monkeypatch,
    ):
        negocio_id = uuid.uuid4()
        await _catalog(client, negocio_id, [])

        async def fake_fees(*args, **kwargs):
            return {
                "delivery_fee": Decimal("30.00"),
                "platform_fee": Decimal("10.00"),
                "distance_km": 3.0,
                "amount_to_collect": Decimal("30.00"),
                "store_charge": Decimal("10.00"),
            }

        monkeypatch.setattr(
            "app.services.shipment_service.calculate_shipment_fees", fake_fees
        )
        payload = {
            "negocio_id": str(negocio_id),
            "referencia": "BEKA-VENTA-123",
            "cliente": {
                "nombre": "Cliente BEKA",
                "telefono": "5550001111",
                "direccion": "Calle 1, Juventino Rosas",
                "lat": 20.64,
                "lng": -100.99,
            },
            "subtotal_producto": 500,
            "cobrar_envio": True,
            "notas": "Entregar por la tarde",
        }
        resp = await client.post(
            "/api/integracion/envios", headers=HEADERS, json=payload
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["comision_plataforma"] == 15.0
        shipment = await db_session.get(Shipment, uuid.UUID(data["envio_id"]))
        assert shipment is not None
        assert shipment.store_id == beka_restaurant.id
        assert shipment.external_reference == "BEKA-VENTA-123"
        assert shipment.collect_amount == Decimal("0.00")
        assert shipment.amount_to_collect == Decimal("30.00")
        assert shipment.store_charge == Decimal("15.00")
        assert shipment.platform_fee == Decimal("15.00")
        assert shipment.created_by_id == beka_restaurant.owner_id

        # Reintento idempotente por referencia.
        again = await client.post(
            "/api/integracion/envios", headers=HEADERS, json=payload
        )
        assert again.status_code == 200, again.text
        assert again.json()["envio_id"] == data["envio_id"]

        count = await db_session.scalar(
            select(Shipment).where(
                Shipment.store_id == beka_restaurant.id,
                Shipment.external_reference == "BEKA-VENTA-123",
            )
        )
        assert count is not None

    async def test_store_pays_shipping_when_not_collecting(
        self, client, db_session, beka_restaurant, monkeypatch,
    ):
        negocio_id = uuid.uuid4()
        await _catalog(client, negocio_id, [])

        async def fake_fees(*args, **kwargs):
            return {
                "delivery_fee": Decimal("30.00"),
                "platform_fee": Decimal("10.00"),
                "distance_km": 3.0,
                "amount_to_collect": Decimal("0.00"),
                "store_charge": Decimal("40.00"),
            }

        monkeypatch.setattr(
            "app.services.shipment_service.calculate_shipment_fees", fake_fees
        )
        resp = await client.post(
            "/api/integracion/envios",
            headers=HEADERS,
            json={
                "negocio_id": str(negocio_id),
                "referencia": "BEKA-VENTA-456",
                "cliente": {
                    "nombre": "Cliente BEKA",
                    "telefono": "5550001111",
                    "direccion": "Calle 1, Juventino Rosas",
                    "lat": 20.64,
                    "lng": -100.99,
                },
                "subtotal_producto": 500,
                "cobrar_envio": False,
            },
        )
        assert resp.status_code == 200, resp.text
        shipment = await db_session.get(Shipment, uuid.UUID(resp.json()["envio_id"]))
        assert shipment.amount_to_collect == Decimal("0.00")
        assert shipment.store_charge == Decimal("45.00")


class TestBekaOrders:
    async def test_orders_only_include_beka_items(
        self, client, db_session, beka_restaurant,
    ):
        negocio_id = uuid.uuid4()
        catalog = await _catalog(
            client,
            negocio_id,
            [
                {
                    "sku": "SKU-1",
                    "nombre": "Producto BEKA",
                    "precio": 100,
                    "imagen": None,
                    "availability_status": "in_stock",
                    "lead_time_days": 0,
                }
            ],
        )
        assert catalog.status_code == 200, catalog.text
        menu_id = uuid.UUID(catalog.json()["items"][0]["menu_item_id"])

        customer = User(
            name="Cliente Pedido",
            email="cliente-beka@test.com",
            phone="5551234567",
            password_hash="x",
            is_active=True,
        )
        db_session.add(customer)
        await db_session.flush()
        order = Order(
            user_id=customer.id,
            restaurant_id=beka_restaurant.id,
            status="delivered",
            subtotal=Decimal("200.00"),
            delivery_fee=Decimal("30.00"),
            total=Decimal("230.00"),
            delivery_address="Calle 1, Juventino Rosas",
            delivery_location="SRID=4326;POINT(-100.99 20.64)",
            payment_method="cash",
            payment_status="paid",
            platform_commission=Decimal("15.00"),
            flat_usage_fee=Decimal("5.00"),
            placed_at=datetime.now(timezone.utc),
        )
        db_session.add(order)
        await db_session.flush()
        db_session.add(
            OrderItem(
                order_id=order.id,
                menu_item_id=menu_id,
                name="Producto BEKA",
                quantity=2,
                unit_price=Decimal("100.00"),
                subtotal=Decimal("200.00"),
            )
        )
        await db_session.commit()

        resp = await client.get(
            "/api/integracion/pedidos",
            headers=HEADERS,
            params={
                "negocio_id": str(negocio_id),
                "desde": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            },
        )
        assert resp.status_code == 200, resp.text
        pedidos = resp.json()["pedidos"]
        assert len(pedidos) == 1
        pedido = pedidos[0]
        assert pedido["order_id"] == str(order.id)
        assert pedido["items"][0]["sku"] == "SKU-1"
        assert pedido["items"][0]["cantidad"] == 2
        assert pedido["estado"] == "DELIVERED"
        assert pedido["metodo_pago"] == "EFECTIVO"
        assert pedido["pagado"] is True
        assert pedido["comision_plataforma"] == 20.0

    async def test_webhook_payload_and_disabled_setting(
        self, client, db_session, session_factory, beka_restaurant, monkeypatch,
    ):
        monkeypatch.setattr(beka_service, "async_session", session_factory)
        negocio_id = uuid.uuid4()
        catalog = await _catalog(
            client,
            negocio_id,
            [
                {
                    "sku": "SKU-W",
                    "nombre": "Producto Webhook",
                    "precio": 50,
                    "imagen": None,
                    "availability_status": "in_stock",
                    "lead_time_days": 0,
                }
            ],
        )
        menu_id = uuid.UUID(catalog.json()["items"][0]["menu_item_id"])
        customer = User(
            name="Cliente Webhook",
            email="webhook-beka@test.com",
            phone="5550000000",
            password_hash="x",
            is_active=True,
        )
        db_session.add(customer)
        await db_session.flush()
        order = Order(
            user_id=customer.id,
            restaurant_id=beka_restaurant.id,
            status="delivered",
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("30.00"),
            total=Decimal("130.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-100.99 20.64)",
            payment_method="cash",
            payment_status="paid",
            platform_commission=Decimal("10.00"),
            flat_usage_fee=Decimal("5.00"),
            placed_at=datetime.now(timezone.utc),
        )
        db_session.add(order)
        await db_session.flush()
        db_session.add(
            OrderItem(
                order_id=order.id,
                menu_item_id=menu_id,
                name="Producto Webhook",
                quantity=1,
                unit_price=Decimal("100.00"),
                subtotal=Decimal("100.00"),
            )
        )
        await db_session.commit()

        captured = []

        async def fake_post(payload):
            captured.append(payload)

        monkeypatch.setattr(beka_service, "_post_webhook", fake_post)
        db_session.add(Setting(key="BEKA_WEBHOOK_ENABLED", value="false"))
        await db_session.commit()
        await beka_service.send_order_webhook(str(order.id))
        assert captured == []

        setting = await db_session.scalar(
            select(Setting).where(Setting.key == "BEKA_WEBHOOK_ENABLED")
        )
        setting.value = "true"
        await db_session.commit()
        await beka_service.send_order_webhook(str(order.id))
        assert len(captured) == 1
        payload = captured[0]
        assert payload["order_id"] == str(order.id)
        assert payload["items"][0]["sku"] == "SKU-W"
        assert payload["estado"] == "DELIVERED"
        assert payload["pagado"] is True
        assert payload["metodo_pago"] == "EFECTIVO"
