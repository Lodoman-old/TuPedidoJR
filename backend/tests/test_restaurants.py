"""Tests for restaurants endpoints: list, detail, create menu item."""

import io
import json
import uuid
from datetime import date, timedelta

import pytest
import xlwt
from httpx import AsyncClient
from openpyxl import Workbook
from sqlalchemy import select

from app.core.constants import OrderStatus
from app.models.delivery_person import DeliveryPerson
from app.models.menu_category import MenuCategory
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.user import User


@pytest.fixture
async def owner_token(client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Rest Owner", "email": "owner@rest.com", "password": "pass1234",
    })
    return resp.json()["access_token"]


@pytest.fixture
async def other_token(client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Other User", "email": "other@test.com", "password": "pass1234",
    })
    return resp.json()["access_token"]


@pytest.fixture
async def seeded_restaurant(db_session, owner_token) -> Restaurant:
    """Create a restaurant owned by owner_token user."""
    from app.api.deps import get_current_user
    from app.core.security import decode_access_token

    payload = decode_access_token(owner_token)
    owner_id = payload["sub"]

    rid = uuid.uuid4()
    r = Restaurant(
        id=rid, name="Test Taquería", description="Best tacos",
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle Test 123", phone="555-0000",
        is_open=True, rating=4.0,
        delivery_radius_m=5000, delivery_fee=10.00,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(r)
    cid = uuid.uuid4()
    cat = MenuCategory(id=cid, restaurant_id=rid, name="Tacos", sort_order=1)
    db_session.add(cat)
    item = MenuItem(id=uuid.uuid4(), restaurant_id=rid, category_id=cid, name="Taco al Pastor",
                    description="Delicious", price=25.00, preparation_time_min=5, is_available=True)
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(r)
    return r


class TestListRestaurants:
    async def test_list_empty(self, client: AsyncClient):
        resp = await client.get("/api/v1/restaurants")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_list_with_data(self, client: AsyncClient, db_session, owner_token):
        from app.core.security import decode_access_token
        payload = decode_access_token(owner_token)
        r = Restaurant(
            name="Mi Resto", owner_id=payload["sub"],
            location="SRID=4326;POINT(-99.13 19.43)",
            address="Address", is_open=True, rating=3.5,
            delivery_radius_m=3000, delivery_fee=5.00,
            affiliation_expires_at=date.today() + timedelta(days=365),
        )
        db_session.add(r)
        await db_session.commit()

        resp = await client.get("/api/v1/restaurants")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["name"] == "Mi Resto"
        assert data[0]["distance_m"] is None

    async def test_list_with_coords(self, client: AsyncClient, db_session, owner_token):
        from app.core.security import decode_access_token
        payload = decode_access_token(owner_token)
        r = Restaurant(
            name="Cerca", owner_id=payload["sub"],
            location="SRID=4326;POINT(-99.13 19.43)",
            address="Address", is_open=True, rating=4.0,
            delivery_radius_m=5000, delivery_fee=10.00,
            affiliation_expires_at=date.today() + timedelta(days=365),
        )
        db_session.add(r)
        await db_session.commit()

        resp = await client.get("/api/v1/restaurants", params={"lat": 19.43, "lng": -99.13})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["distance_m"] is not None

    async def test_list_with_search(self, client: AsyncClient, db_session, owner_token):
        from app.core.security import decode_access_token
        payload = decode_access_token(owner_token)
        r1 = Restaurant(name="Tacos El Norte", owner_id=payload["sub"],
                        location="SRID=4326;POINT(-99.13 19.43)",
                        address="A", is_open=True, rating=4.0,
                        delivery_radius_m=5000, delivery_fee=10.00,
                        affiliation_expires_at=date.today() + timedelta(days=365))
        r2 = Restaurant(name="Pizza Mia", owner_id=payload["sub"],
                        location="SRID=4326;POINT(-99.13 19.43)",
                        address="B", is_open=True, rating=4.0,
                        delivery_radius_m=5000, delivery_fee=10.00,
                        affiliation_expires_at=date.today() + timedelta(days=365))
        db_session.add_all([r1, r2])
        await db_session.commit()

        resp = await client.get("/api/v1/restaurants", params={"q": "tacos"})
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert "Tacos" in data[0]["name"]


class TestGetRestaurant:
    async def test_get_success(self, client: AsyncClient, seeded_restaurant):
        resp = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "Test Taquería"
        assert len(data["categories"]) == 1
        assert len(data["menu"]) == 1
        assert data["menu"][0]["name"] == "Taco al Pastor"

    async def test_get_not_found(self, client: AsyncClient):
        resp = await client.get("/api/v1/restaurants/00000000-0000-0000-0000-000000000000")
        assert resp.status_code == 404


class TestMenuCategories:
    async def test_owner_can_rename_category(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        category = detail.json()["categories"][0]
        resp = await client.patch(
            f"/api/v1/restaurants/{seeded_restaurant.id}/categories/{category['id']}",
            json={"name": "Tacos corregidos"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "Tacos corregidos"

    async def test_non_owner_cannot_rename_category(
        self, client: AsyncClient, seeded_restaurant, other_token,
    ):
        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        category = detail.json()["categories"][0]
        resp = await client.patch(
            f"/api/v1/restaurants/{seeded_restaurant.id}/categories/{category['id']}",
            json={"name": "Nombre ajeno"},
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert resp.status_code == 403

    async def test_owner_can_delete_category_and_move_items(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        category = detail.json()["categories"][0]
        created = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/categories",
            json={"name": "Snacks 2"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        destination = created.json()
        resp = await client.delete(
            f"/api/v1/restaurants/{seeded_restaurant.id}/categories/{category['id']}",
            params={"move_to": destination["id"]},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 204
        after = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        data = after.json()
        assert [c["id"] for c in data["categories"]] == [destination["id"]]
        assert data["menu"][0]["category_id"] == destination["id"]

    async def test_owner_can_delete_category_leaving_items_uncategorized(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        category = detail.json()["categories"][0]
        resp = await client.delete(
            f"/api/v1/restaurants/{seeded_restaurant.id}/categories/{category['id']}",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 204
        after = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        data = after.json()
        assert data["categories"] == []
        assert data["menu"][0]["category_id"] is None


class TestCreateMenuItem:
    async def test_create_as_owner(self, client: AsyncClient, seeded_restaurant, owner_token):
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu",
            json={"name": "Quesadilla", "price": 30.00, "preparation_time_min": 5},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "Quesadilla"
        assert float(data["price"]) == 30.0

    async def test_create_open_price_item(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu",
            json={
                "name": "Pescado entero",
                "price": 0,
                "open_price": True,
                "price_note": "Precio según tamaño",
            },
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["open_price"] is True
        assert data["price_note"] == "Precio según tamaño"

    async def test_create_price_on_request_item(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu",
            json={"name": "Pescado entero", "price": 0, "price_on_request": True},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["price_on_request"] is True
        assert float(data["price"]) == 0.0

    async def test_price_on_request_requires_special_orders(
        self, client: AsyncClient, seeded_restaurant, owner_token, db_session,
    ):
        seeded_restaurant.accepts_custom_requests = False
        await db_session.commit()
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu",
            json={"name": "Pescado entero", "price": 0, "price_on_request": True},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 400
        assert "Pedidos especiales" in resp.json()["detail"]

    async def test_create_as_non_owner(self, client: AsyncClient, seeded_restaurant, other_token):
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu",
            json={"name": "Quesadilla", "price": 30.00},
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert resp.status_code == 403

    async def test_create_unauthorized(self, client: AsyncClient, seeded_restaurant):
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu",
            json={"name": "Quesadilla", "price": 30.00},
        )
        assert resp.status_code == 401

    async def test_create_invalid_restaurant(self, client: AsyncClient, owner_token):
        resp = await client.post(
            "/api/v1/restaurants/00000000-0000-0000-0000-000000000000/menu",
            json={"name": "Test", "price": 10.00},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 404


class TestUpdateMenuItem:
    async def _first_item(self, client, restaurant):
        data = (await client.get(f"/api/v1/restaurants/{restaurant.id}")).json()
        return data["menu"][0]

    async def test_update_name_and_price(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        item = await self._first_item(client, seeded_restaurant)
        resp = await client.patch(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/{item['id']}",
            json={"name": "Taco al Pastor grande", "price": 32.50},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "Taco al Pastor grande"
        assert float(data["price"]) == 32.5
        assert data["description"] == item["description"]

    async def test_update_as_non_owner(
        self, client: AsyncClient, seeded_restaurant, other_token,
    ):
        item = await self._first_item(client, seeded_restaurant)
        resp = await client.patch(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/{item['id']}",
            json={"price": 99},
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert resp.status_code == 403

    async def test_update_unknown_item(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        resp = await client.patch(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/00000000-0000-0000-0000-000000000000",
            json={"price": 99},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 404

    async def test_update_zero_price_allowed_for_size_based_items(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        item = await self._first_item(client, seeded_restaurant)
        resp = await client.patch(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/{item['id']}",
            json={"price": 0},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        assert float(resp.json()["price"]) == 0.0

        negative = await client.patch(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/{item['id']}",
            json={"price": -1},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert negative.status_code == 422


class TestRestaurantLocation:
    async def test_update_and_get_location(
        self, client: AsyncClient, seeded_restaurant, owner_token, other_token,
    ):
        rid = seeded_restaurant.id
        headers = {"Authorization": f"Bearer {owner_token}"}
        resp = await client.patch(
            f"/api/v1/restaurants/{rid}/location",
            headers=headers,
            json={"lat": 20.65, "lng": -100.99, "address": "Calle Prueba 123, Centro"},
        )
        assert resp.status_code == 200
        assert resp.json()["lat"] == 20.65
        assert resp.json()["lng"] == -100.99

        got = await client.get(f"/api/v1/restaurants/{rid}/location", headers=headers)
        assert got.status_code == 200
        assert got.json()["address"] == "Calle Prueba 123, Centro"
        assert got.json()["lat"] == 20.65

        forbidden = await client.get(
            f"/api/v1/restaurants/{rid}/location",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert forbidden.status_code == 403


class TestRestaurantPayouts:
    async def test_earnings_and_payout_flow(
        self, client: AsyncClient, db_session, seeded_restaurant, owner_token, other_token,
    ):
        from app.core.security import decode_access_token

        owner_id = decode_access_token(owner_token)["sub"]
        db_session.add(Order(
            user_id=owner_id,
            restaurant_id=seeded_restaurant.id,
            status="delivered",
            subtotal=200,
            delivery_fee=20,
            total=225,
            delivery_address="Calle Test 123",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            platform_commission=30,
            flat_usage_fee=5,
            delivery_earnings=20,
            payment_method="cash",
        ))
        await db_session.commit()

        headers = {"Authorization": f"Bearer {owner_token}"}
        rid = seeded_restaurant.id

        resp = await client.get(f"/api/v1/restaurants/{rid}/earnings", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        # Restaurant only absorbs the commission; the flat fee is paid by the customer.
        assert float(data["net_earned"]) == 170.0
        assert float(data["available_for_payout"]) == 170.0
        assert float(data["due_to_platform"]) == 0.0

        first = await client.post(f"/api/v1/restaurants/{rid}/request-payout", headers=headers)
        assert first.status_code == 200
        assert float(first.json()["net_payout"]) == 170.0

        second = await client.post(f"/api/v1/restaurants/{rid}/request-payout", headers=headers)
        assert second.status_code == 400

        payouts = await client.get(f"/api/v1/restaurants/{rid}/payouts", headers=headers)
        assert payouts.status_code == 200
        assert len(payouts.json()) == 1

        forbidden = await client.get(
            f"/api/v1/restaurants/{rid}/payouts",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert forbidden.status_code == 403

async def test_platform_delivery_fee_is_estimated_not_zero(
    client: AsyncClient, db_session, owner_token
):
    from app.core.security import decode_access_token

    payload = decode_access_token(owner_token)
    rid = uuid.uuid4()
    db_session.add(Restaurant(
        id=rid, name="Envío Plataforma", owner_id=payload["sub"],
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1", is_open=True, rating=4.0,
        delivery_mode="platform", delivery_fee=0,
        delivery_radius_m=5000,
        affiliation_expires_at=date.today() + timedelta(days=365),
    ))
    await db_session.commit()

    resp = await client.get(
        "/api/v1/restaurants", params={"lat": 19.43, "lng": -99.13}
    )
    assert resp.status_code == 200
    row = next(r for r in resp.json() if r["id"] == str(rid))
    assert float(row["estimated_delivery_fee"]) == 25.0


async def test_platform_delivery_fee_uses_route_distance_and_integer_rounding(
    client: AsyncClient, db_session, owner_token, monkeypatch
):
    from app.core.security import decode_access_token
    from app.services import route_service, settings_cache
    from app.services.setting_service import set_setting

    payload = decode_access_token(owner_token)
    rid = uuid.uuid4()
    db_session.add(Restaurant(
        id=rid, name="Envío Ruta Real", owner_id=payload["sub"],
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1", is_open=True, rating=4.0,
        delivery_mode="platform", delivery_fee=0,
        delivery_radius_m=5000,
        affiliation_expires_at=date.today() + timedelta(days=365),
    ))
    await db_session.commit()
    settings_cache.clear()
    await set_setting(db_session, "DELIVERY_BASE_FEE", "25")
    await set_setting(db_session, "DELIVERY_FREE_RADIUS_KM", "1.5")
    await set_setting(db_session, "DELIVERY_EXTRA_FEE_PER_KM", "5")
    await set_setting(db_session, "OSRM_URL", "http://osrm.test")

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"routes": [{"distance": 1900.0, "duration": 300.0}]}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(route_service.httpx, "AsyncClient", FakeClient)
    route_service.clear_route_cache()

    resp = await client.get(
        "/api/v1/restaurants", params={"lat": 19.45, "lng": -99.13}
    )
    assert resp.status_code == 200
    row = next(r for r in resp.json() if r["id"] == str(rid))
    assert round(float(row["distance_m"])) == 1900
    # 1.9 km con radio 1.5 km: 25 + 0.4 * 5 = 27, igual que el checkout.
    assert float(row["estimated_delivery_fee"]) == 27.0


def _menu_csv(rows: list[list[str]], delimiter: str = ",") -> bytes:
    lines = [delimiter.join(row) for row in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _menu_xlsx(rows: list[list[object]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _menu_xls(rows: list[list[object]], sheet_name: str = "Reporte") -> bytes:
    workbook = xlwt.Workbook()
    sheet = workbook.add_sheet(sheet_name)
    for row_index, row in enumerate(rows):
        for column_index, value in enumerate(row):
            sheet.write(row_index, column_index, value)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


class TestMenuImport:
    async def test_preview_then_apply_updates_and_creates(
        self, client: AsyncClient, seeded_restaurant, owner_token, db_session,
    ):
        data = _menu_csv([
            ["nombre", "precio", "categoria", "descripcion", "disponible"],
            ["Taco al Pastor", "30.00", "Tacos", "Con piña", "si"],
            ["Quesadilla", "$45.50", "Bebidas", "Queso extra", "si"],
            ["Sin precio", "", "Tacos", "", "si"],
        ])
        headers = {"Authorization": f"Bearer {owner_token}"}
        url = f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import"

        preview = await client.post(
            url, params={"dry_run": "true"},
            files={"file": ("menu.csv", data, "text/csv")}, headers=headers,
        )
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["applied"] is False
        assert body["summary"]["update"] == 1
        assert body["summary"]["create"] == 1
        assert body["summary"]["error"] == 1
        assert body["categories_to_create"] == ["Bebidas"]

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        item = next(i for i in detail.json()["menu"] if i["name"] == "Taco al Pastor")
        assert float(item["price"]) == 25.0

        applied = await client.post(
            url, params={"dry_run": "false"},
            files={"file": ("menu.csv", data, "text/csv")}, headers=headers,
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["applied"] is True

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        menu = {item["name"]: item for item in detail.json()["menu"]}
        assert float(menu["Taco al Pastor"]["price"]) == 30.0
        assert menu["Taco al Pastor"]["description"] == "Con piña"
        assert float(menu["Quesadilla"]["price"]) == 45.5
        assert menu["Quesadilla"]["category_id"] is not None
        assert "Bebidas" in {c["name"] for c in detail.json()["categories"]}
        assert "Sin precio" not in menu

    async def test_preview_is_not_persisted(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_csv([
            ["nombre", "precio"],
            ["Taco al Pastor", "99.00"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "true"},
            files={"file": ("menu.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["summary"]["update"] == 1

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        item = next(i for i in detail.json()["menu"] if i["name"] == "Taco al Pastor")
        assert float(item["price"]) == 25.0

    async def test_xlsx_import(self, client: AsyncClient, seeded_restaurant, owner_token):
        data = _menu_xlsx([
            ["nombre", "precio", "categoria", "disponible"],
            ["Taco al Pastor", 35, "Tacos", "no"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "false"},
            files={
                "file": (
                    "menu.xlsx", data,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["summary"]["update"] == 1

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        item = next(i for i in detail.json()["menu"] if i["name"] == "Taco al Pastor")
        assert float(item["price"]) == 35.0
        assert item["is_available"] is False

    async def test_update_existing_can_be_disabled(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_csv([
            ["nombre", "precio"],
            ["Taco al Pastor", "99.00"],
            ["Producto nuevo", "10.00"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "false", "update_existing": "false"},
            files={"file": ("menu.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["summary"]["skipped"] == 1
        assert resp.json()["summary"]["create"] == 1

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        menu = {item["name"]: item for item in detail.json()["menu"]}
        assert float(menu["Taco al Pastor"]["price"]) == 25.0
        assert float(menu["Producto nuevo"]["price"]) == 10.0

    async def test_import_requires_manager_permission(
        self, client: AsyncClient, seeded_restaurant, other_token,
    ):
        data = _menu_csv([
            ["nombre", "precio"],
            ["Taco al Pastor", "99.00"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "true"},
            files={"file": ("menu.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert resp.status_code == 403

    async def test_invalid_files_return_clear_errors(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        headers = {"Authorization": f"Bearer {owner_token}"}
        url = f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import"

        no_price = _menu_csv([["nombre", "categoria"], ["Taco", "Tacos"]])
        resp = await client.post(
            url, params={"dry_run": "true"},
            files={"file": ("menu.csv", no_price, "text/csv")}, headers=headers,
        )
        assert resp.status_code == 400
        assert "precio" in resp.json()["detail"].lower()

        resp = await client.post(
            url, params={"dry_run": "true"},
            files={"file": ("menu.xls", b"old", "application/vnd.ms-excel")},
            headers=headers,
        )
        assert resp.status_code == 400
        assert ".xls" in resp.json()["detail"]

        resp = await client.post(
            url, params={"dry_run": "true"},
            files={"file": ("menu.csv", b"", "text/csv")}, headers=headers,
        )
        assert resp.status_code == 400

    async def test_duplicate_existing_names_are_reported(
        self, client: AsyncClient, seeded_restaurant, owner_token, db_session,
    ):
        db_session.add(MenuItem(
            restaurant_id=seeded_restaurant.id,
            name="taco al pastor",
            price=20,
            is_available=True,
        ))
        await db_session.commit()

        data = _menu_csv([
            ["nombre", "precio"],
            ["Taco al Pastor", "40.00"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "true"},
            files={"file": ("menu.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["summary"]["error"] == 1
        assert "2 productos" in resp.json()["details"][0]["message"]

    async def test_repeated_names_inside_file_are_reported(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_csv([
            ["nombre", "precio"],
            ["Producto repetido", "10.00"],
            ["producto  repetido", "20.00"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "true"},
            files={"file": ("menu.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["summary"]["error"] == 2
        assert all("se repite" in item["message"] for item in body["details"])

    async def test_export_current_menu_as_csv(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        resp = await client.get(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/export",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        text = resp.content.decode("utf-8-sig")
        lines = text.strip().splitlines()
        assert lines[0] == "nombre,precio,categoria,descripcion,disponible"
        assert any("Taco al Pastor" in line for line in lines[1:])
        assert any("Tacos" in line for line in lines[1:])

    async def test_export_requires_manager_permission(
        self, client: AsyncClient, seeded_restaurant, other_token,
    ):
        resp = await client.get(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/export",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert resp.status_code == 403

    async def test_inspect_returns_sheets_and_rows(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        workbook = Workbook()
        first = workbook.active
        first.title = "Reporte"
        first.append(["REPORTE ELEVENTA"])
        first.append(["Campo1", "Campo2", "Campo3"])
        first.append(["Taco al Pastor", "25.00", "Tacos"])
        second = workbook.create_sheet("Catalogo")
        second.append(["nombre", "precio", "categoria"])
        second.append(["Quesadilla", "30.00", "Bebidas"])
        buffer = io.BytesIO()
        workbook.save(buffer)

        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import/inspect",
            files={
                "file": (
                    "reporte.xlsx", buffer.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [sheet["name"] for sheet in body["sheets"]] == ["Reporte", "Catalogo"]
        assert body["sheets"][0]["rows"][1][0] == "Campo1"
        assert body["sheets"][1]["suggested"]["header_row"] == 1
        assert body["sheets"][1]["suggested"]["columns"]["name"] == 0
        assert body["saved_mapping"] is None

    async def test_import_with_custom_mapping_and_saved_mapping(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Reporte"
        sheet.append(["REPORTE DE PRODUCTOS"])
        sheet.append(["Campo A", "Campo B", "Campo C", "Campo D"])
        sheet.append(["Taco al Pastor", "30.00", "Tacos", "Con piña"])
        buffer = io.BytesIO()

        workbook.save(buffer)
        mapping = {
            "sheet": "Reporte",
            "header_row": 2,
            "data_start_row": 3,
            "columns": {
                "name": 0,
                "price": 1,
                "category": 2,
                "description": 3,
            },
        }
        headers = {"Authorization": f"Bearer {owner_token}"}
        url = f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import"

        resp = await client.post(
            url,
            params={"dry_run": "false"},
            data={"mapping": json.dumps(mapping)},
            files={
                "file": (
                    "reporte.xlsx", buffer.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["summary"]["update"] == 1

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        item = next(i for i in detail.json()["menu"] if i["name"] == "Taco al Pastor")
        assert float(item["price"]) == 30.0
        assert item["description"] == "Con piña"

        inspected = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import/inspect",
            files={
                "file": (
                    "reporte.xlsx", buffer.getvalue(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            headers=headers,
        )
        assert inspected.status_code == 200
        assert inspected.json()["saved_mapping"] == mapping

    async def test_custom_mapping_requires_name_and_price(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_csv([
            ["A", "B", "C"],
            ["Taco al Pastor", "25.00", "Tacos"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "true"},
            data={"mapping": json.dumps({
                "header_row": None,
                "data_start_row": 2,
                "columns": {"name": 0},
            })},
            files={"file": ("menu.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 400
        assert "producto y precio" in resp.json()["detail"]

    async def test_custom_mapping_rejects_missing_column(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_csv([
            ["A", "B"],
            ["Taco al Pastor", "25.00"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "true"},
            data={"mapping": json.dumps({
                "header_row": None,
                "data_start_row": 2,
                "columns": {"name": 0, "price": 99},
            })},
            files={"file": ("menu.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 400
        assert "no existe" in resp.json()["detail"]

    async def test_inspect_suggests_data_start_for_pos_style_file(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_csv([
            ["REPORTE DE PRODUCTOS", "", "", ""],
            ["Campo A", "Campo B", "Campo C", "Campo D"],
            ["Taco al Pastor", "30.00", "Tacos", "Con piña"],
        ])
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import/inspect",
            files={"file": ("pos.csv", data, "text/csv")},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 200
        suggested = resp.json()["sheets"][0]["suggested"]
        assert suggested["header_row"] == 2
        assert suggested["data_start_row"] == 3
        assert suggested["columns"] == {}

    async def test_xls_import_and_inspect(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_xls([
            ["nombre", "precio", "categoria"],
            ["Taco al Pastor", 32.5, "Tacos"],
        ], sheet_name="Catalogo")
        headers = {"Authorization": f"Bearer {owner_token}"}

        inspected = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import/inspect",
            files={"file": ("reporte.xls", data, "application/vnd.ms-excel")},
            headers=headers,
        )
        assert inspected.status_code == 200, inspected.text
        sheet = inspected.json()["sheets"][0]
        assert sheet["name"] == "Catalogo"
        assert sheet["rows"][1][0] == "Taco al Pastor"

        applied = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import",
            params={"dry_run": "false"},
            files={"file": ("reporte.xls", data, "application/vnd.ms-excel")},
            headers=headers,
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["summary"]["update"] == 1

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        item = next(i for i in detail.json()["menu"] if i["name"] == "Taco al Pastor")
        assert float(item["price"]) == 32.5

    async def test_zero_prices_are_skipped_by_default(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        data = _menu_csv([
            ["nombre", "precio"],
            ["Taco al Pastor", "0.00"],
            ["Producto gratis", "0"],
        ])
        headers = {"Authorization": f"Bearer {owner_token}"}
        url = f"/api/v1/restaurants/{seeded_restaurant.id}/menu/import"

        preview = await client.post(
            url, params={"dry_run": "true"},
            files={"file": ("menu.csv", data, "text/csv")}, headers=headers,
        )
        assert preview.status_code == 200
        assert preview.json()["summary"]["skipped"] == 2
        assert preview.json()["summary"]["update"] == 0
        assert preview.json()["summary"]["create"] == 0

        applied = await client.post(
            url, params={"dry_run": "false"},
            files={"file": ("menu.csv", data, "text/csv")}, headers=headers,
        )
        assert applied.status_code == 200
        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        menu = {item["name"]: item for item in detail.json()["menu"]}
        assert float(menu["Taco al Pastor"]["price"]) == 25.0
        assert "Producto gratis" not in menu

        with_zero = await client.post(
            url, params={"dry_run": "true", "skip_zero_price": "false"},
            files={"file": ("menu.csv", data, "text/csv")}, headers=headers,
        )
        assert with_zero.status_code == 200
        assert with_zero.json()["summary"]["update"] == 1
        assert with_zero.json()["summary"]["create"] == 1

    async def test_delete_menu_item_preserves_order_history(
        self, client: AsyncClient, seeded_restaurant, owner_token, db_session,
    ):
        from app.core.security import decode_access_token

        owner_id = decode_access_token(owner_token)["sub"]
        item = await db_session.scalar(
            select(MenuItem).where(MenuItem.restaurant_id == seeded_restaurant.id)
        )
        order = Order(
            user_id=owner_id,
            restaurant_id=seeded_restaurant.id,
            status="delivered",
            subtotal=25,
            delivery_fee=0,
            total=25,
            delivery_address="Calle Test 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="paid",
        )
        db_session.add(order)
        await db_session.flush()
        order_item = OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            name=item.name,
            quantity=1,
            unit_price=25,
            subtotal=25,
        )
        db_session.add(order_item)
        await db_session.commit()

        resp = await client.delete(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/{item.id}",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code == 204

        await db_session.refresh(order_item)
        assert order_item.menu_item_id is None
        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        assert detail.json()["menu"] == []

    async def test_bulk_delete_menu_items(
        self, client: AsyncClient, seeded_restaurant, owner_token,
    ):
        headers = {"Authorization": f"Bearer {owner_token}"}
        created_ids = []
        for name in ("Producto A", "Producto B"):
            created = await client.post(
                f"/api/v1/restaurants/{seeded_restaurant.id}/menu",
                json={"name": name, "price": 10},
                headers=headers,
            )
            assert created.status_code == 201
            created_ids.append(created.json()["id"])

        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/bulk-delete",
            json={"item_ids": created_ids},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["deleted"] == 2

        detail = await client.get(f"/api/v1/restaurants/{seeded_restaurant.id}")
        names = {item["name"] for item in detail.json()["menu"]}
        assert names == {"Taco al Pastor"}

    async def test_bulk_delete_requires_manager_permission(
        self, client: AsyncClient, seeded_restaurant, other_token,
    ):
        resp = await client.post(
            f"/api/v1/restaurants/{seeded_restaurant.id}/menu/bulk-delete",
            json={"item_ids": [str(uuid.uuid4())]},
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert resp.status_code == 403
