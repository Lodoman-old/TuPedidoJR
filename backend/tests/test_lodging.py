"""Tests for lodging (hoteles, casas y cabañas)."""

import uuid
from datetime import date, time, timedelta

import pytest
from httpx import AsyncClient

from app.models.business_service import BusinessService
from app.models.lodging_rate import LodgingRate
from app.models.restaurant import Restaurant


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _next_friday() -> date:
    today = date.today()
    days = (4 - today.weekday()) % 7
    if days == 0:
        days = 7
    return today + timedelta(days=days)


def test_zone_slug_normalizes_names():
    from app.services.lodging_service import zone_slug

    assert zone_slug("Centro") == "centro"
    assert zone_slug("Comunidad de Arriba") == "comunidad-de-arriba"
    assert zone_slug("Niños Héroes") == "ninos-heroes"


@pytest.fixture
async def owner_token(client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Hotel Owner", "email": "hotel-owner@test.com", "password": "pass1234",
    })
    return resp.json()["access_token"]


@pytest.fixture
async def customer_token(client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Hotel Guest", "email": "hotel-guest@test.com", "password": "pass1234",
    })
    return resp.json()["access_token"]


@pytest.fixture
async def other_token(client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Other Hotel", "email": "other-hotel@test.com", "password": "pass1234",
    })
    return resp.json()["access_token"]


@pytest.fixture
async def lodging(db_session, owner_token):
    from app.core.security import decode_access_token

    owner_id = decode_access_token(owner_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        owner_id=owner_id,
        name="Hotel Centro",
        description="Hotel de prueba",
        business_type="lodging",
        lodging_type="hotel",
        neighborhood="Centro",
        landmark="Frente a la plaza",
        location="SRID=4326;POINT(-100.995 20.643)",
        address="Calle Principal 1",
        phone="555-0000",
        is_open=True,
        rating=4.5,
        delivery_radius_m=3000,
        delivery_fee=0,
        status="active",
        public_page_enabled=True,
        catalog_enabled=False,
        appointments_enabled=False,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.flush()
    unit = BusinessService(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Habitación doble",
        description="Cama king size",
        price=850,
        stock=2,
        is_rental=True,
        is_active=True,
        duration_min=1440,
        capacity_adults=2,
        capacity_children=1,
        bedrooms=1,
        bathrooms=1,
        beds=1,
        min_nights=1,
        check_in_time=time(15, 0),
        check_out_time=time(12, 0),
        amenities="WiFi, Estacionamiento",
    )
    db_session.add(unit)
    await db_session.commit()
    await db_session.refresh(restaurant)
    await db_session.refresh(unit)
    return restaurant, unit


class TestLodgingSearch:
    async def test_search_returns_lodging(self, client, lodging):
        restaurant, unit = lodging
        resp = await client.get("/api/v1/lodging/search", params={"guests": 2})
        assert resp.status_code == 200
        rows = resp.json()
        assert any(row["id"] == str(restaurant.id) for row in rows)
        row = next(row for row in rows if row["id"] == str(restaurant.id))
        assert row["lodging_type"] == "hotel"
        assert row["neighborhood"] == "Centro"
        assert float(row["price_from"]) == 850.0
        assert row["units_count"] == 1

    async def test_search_by_zone(self, client, lodging):
        resp = await client.get("/api/v1/lodging/search", params={"zone": "Centro"})
        assert resp.status_code == 200
        assert resp.json()
        empty = await client.get("/api/v1/lodging/search", params={"zone": "Otra"})
        assert empty.status_code == 200
        assert empty.json() == []

    async def test_property_detail(self, client, lodging):
        restaurant, _ = lodging
        resp = await client.get(f"/api/v1/lodging/{restaurant.id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["property"]["name"] == "Hotel Centro"
        assert data["units"][0]["capacity_adults"] == 2
        assert "WiFi" in data["property"]["amenities"]

    async def test_lodging_pages_load(self, client, lodging):
        restaurant, _ = lodging
        search_page = await client.get("/web/hoteles")
        assert search_page.status_code == 200
        detail_page = await client.get(f"/web/hoteles/{restaurant.id}")
        assert detail_page.status_code == 200

    async def test_zone_page_shows_properties(self, client, lodging):
        restaurant, _ = lodging
        page = await client.get("/web/hoteles/zona/centro")
        assert page.status_code == 200
        assert "Hoteles y alojamiento en Centro" in page.text
        assert "Hotel Centro" in page.text
        assert f"/web/hoteles/{restaurant.id}" in page.text
        assert "/web/hoteles/zona/centro" in page.text

    async def test_unknown_zone_returns_404(self, client):
        page = await client.get("/web/hoteles/zona/zona-inexistente")
        assert page.status_code == 404


class TestLodgingAvailability:
    async def test_availability_counts_free_units(self, client, lodging):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=1)
        check_out = check_in + timedelta(days=2)
        resp = await client.get(
            f"/api/v1/lodging/{restaurant.id}/availability",
            params={"check_in": check_in.isoformat(), "check_out": check_out.isoformat(), "guests": 2},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["nights"] == 2
        row = data["units"][0]
        assert row["available"] is True
        assert row["available_quantity"] == 2
        assert float(row["nightly_total"]) == 1700.0

    async def test_weekend_price_applies(self, client, lodging, db_session):
        restaurant, unit = lodging
        unit.weekend_price = 950
        await db_session.commit()
        friday = _next_friday()
        check_out = friday + timedelta(days=2)
        resp = await client.get(
            f"/api/v1/lodging/{restaurant.id}/availability",
            params={"check_in": friday.isoformat(), "check_out": check_out.isoformat(), "guests": 2},
        )
        assert resp.status_code == 200
        row = resp.json()["units"][0]
        assert float(row["nightly_total"]) == 1900.0
        assert all(item["label"] == "Fin de semana" for item in row["nightly_breakdown"])

    async def test_special_rate_overrides_base_price(self, client, lodging, db_session):
        restaurant, unit = lodging
        start = date.today() + timedelta(days=20)
        end = start + timedelta(days=2)
        db_session.add(LodgingRate(
            unit_id=unit.id,
            name="Temporada alta",
            start_date=start,
            end_date=end,
            price_per_night=1100,
            min_nights=1,
        ))
        await db_session.commit()
        resp = await client.get(
            f"/api/v1/lodging/{restaurant.id}/availability",
            params={"check_in": start.isoformat(), "check_out": end.isoformat(), "guests": 2},
        )
        assert resp.status_code == 200
        row = resp.json()["units"][0]
        assert float(row["nightly_total"]) == 2200.0
        assert all(item["label"] == "Temporada alta" for item in row["nightly_breakdown"])


class TestLodgingBooking:
    async def test_create_cash_booking(self, client, lodging, customer_token):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=1)
        check_out = check_in + timedelta(days=2)
        resp = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "children": 0,
                "client_name": "Huésped Prueba",
                "client_phone": "555-1111",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["booking_kind"] == "lodging"
        assert data["status"] == "confirmed"
        assert data["items"][0]["nights"] == 2
        assert data["adults"] == 2

        availability = await client.get(
            f"/api/v1/lodging/{restaurant.id}/availability",
            params={"check_in": check_in.isoformat(), "check_out": check_out.isoformat(), "guests": 2},
        )
        assert availability.json()["units"][0]["available_quantity"] == 1

    async def test_overbooking_is_rejected(self, client, lodging, customer_token):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=3)
        check_out = check_in + timedelta(days=1)
        payload = {
            "unit_id": str(unit.id),
            "quantity": 2,
            "check_in": check_in.isoformat(),
            "check_out": check_out.isoformat(),
            "adults": 2,
            "client_name": "Grupo",
            "payment_mode": "cash",
            "payment_method": "cash",
            "accept_terms": True,
        }
        first = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token), json=payload,
        )
        assert first.status_code == 201, first.text
        second = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token), json=payload,
        )
        assert second.status_code == 409

    async def test_min_nights_is_enforced(self, client, lodging, customer_token, db_session):
        restaurant, unit = lodging
        unit.min_nights = 3
        await db_session.commit()
        check_in = date.today() + timedelta(days=5)
        check_out = check_in + timedelta(days=1)
        resp = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert resp.status_code == 400
        assert "mínima" in resp.json()["detail"].lower()

    async def test_capacity_is_enforced(self, client, lodging, customer_token):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=7)
        check_out = check_in + timedelta(days=1)
        resp = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 5,
                "children": 0,
                "client_name": "Huésped",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert resp.status_code == 400
        assert "huéspedes" in resp.json()["detail"].lower()


class TestLodgingOwner:
    async def test_lodging_registration_saves_type_and_zone(self, client, db_session):
        resp = await client.post("/api/v1/restaurant-registration", json={
            "owner_name": "Casa Luna",
            "email": "casa-luna@test.com",
            "phone": "5550003333",
            "password": "pass1234",
            "restaurant_name": "Cabaña Luna",
            "business_type": "lodging",
            "lodging_type": "cabin",
            "neighborhood": "La Luz",
            "landmark": "Camino a la presa",
            "address": "Camino a la presa s/n, La Luz",
            "lat": 20.65,
            "lng": -101.0,
        })
        assert resp.status_code == 201, resp.text
        from sqlalchemy import select
        restaurant = await db_session.scalar(
            select(Restaurant).where(Restaurant.name == "Cabaña Luna")
        )
        assert restaurant is not None
        assert restaurant.business_type == "lodging"
        assert restaurant.lodging_type == "cabin"
        assert restaurant.neighborhood == "La Luz"
        assert restaurant.landmark == "Camino a la presa"
        assert restaurant.catalog_enabled is False

    async def test_owner_can_create_and_edit_unit(self, client, lodging, owner_token):
        restaurant, _ = lodging
        created = await client.post(
            f"/api/v1/lodging/{restaurant.id}/units",
            headers=_headers(owner_token),
            json={
                "name": "Cabaña Luna",
                "price": 1200,
                "stock": 1,
                "capacity_adults": 4,
                "capacity_children": 2,
                "bedrooms": 2,
                "bathrooms": 1,
                "beds": 2,
                "amenities": ["Cocina", "WiFi"],
                "min_nights": 2,
            },
        )
        assert created.status_code == 201, created.text
        unit_id = created.json()["id"]
        assert created.json()["amenities"] == ["Cocina", "WiFi"]

        edited = await client.patch(
            f"/api/v1/lodging/{restaurant.id}/units/{unit_id}",
            headers=_headers(owner_token),
            json={"price": 1300, "min_nights": 3},
        )
        assert edited.status_code == 200
        assert float(edited.json()["price"]) == 1300.0
        assert edited.json()["min_nights"] == 3

    async def test_owner_can_manage_extras(self, client, lodging, owner_token):
        restaurant, _ = lodging
        created = await client.post(
            f"/api/v1/lodging/{restaurant.id}/extras",
            headers=_headers(owner_token),
            json={"name": "Desayuno", "price": 120, "charge_type": "guest"},
        )
        assert created.status_code == 201, created.text
        extra_id = created.json()["id"]
        assert created.json()["charge_type"] == "guest"

        edited = await client.patch(
            f"/api/v1/lodging/{restaurant.id}/extras/{extra_id}",
            headers=_headers(owner_token),
            json={"price": 150, "is_active": False},
        )
        assert edited.status_code == 200
        assert float(edited.json()["price"]) == 150.0

        detail = await client.get(f"/api/v1/lodging/{restaurant.id}")
        assert detail.status_code == 200
        assert detail.json()["extras"] == []

        deleted = await client.delete(
            f"/api/v1/lodging/{restaurant.id}/extras/{extra_id}",
            headers=_headers(owner_token),
        )
        assert deleted.status_code == 204

    async def test_booking_with_extras(self, client, lodging, owner_token, customer_token):
        restaurant, unit = lodging
        extra = await client.post(
            f"/api/v1/lodging/{restaurant.id}/extras",
            headers=_headers(owner_token),
            json={"name": "Desayuno", "price": 120, "charge_type": "guest"},
        )
        assert extra.status_code == 201
        extra_id = extra.json()["id"]
        detail = await client.get(f"/api/v1/lodging/{restaurant.id}")
        assert any(item["name"] == "Desayuno" for item in detail.json()["extras"])

        check_in = date.today() + timedelta(days=15)
        check_out = check_in + timedelta(days=1)
        resp = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "children": 0,
                "client_name": "Huésped con desayuno",
                "payment_mode": "cash",
                "payment_method": "cash",
                "extras": [{"extra_id": extra_id, "quantity": 1}],
                "accept_terms": True,
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["extras"][0]["name"] == "Desayuno"
        assert float(data["extras"][0]["subtotal"]) == 240.0
        # 1 noche base 850 + desayuno 2 huéspedes x 120 + cuota cliente 10.
        assert float(data["cash_due"]) == 1100.0

    async def test_owner_can_create_rate_and_overlap_is_rejected(
        self, client, lodging, owner_token,
    ):
        restaurant, unit = lodging
        start = date.today() + timedelta(days=40)
        end = start + timedelta(days=3)
        payload = {
            "name": "Puente",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "price_per_night": 1400,
            "min_nights": 2,
        }
        created = await client.post(
            f"/api/v1/lodging/{restaurant.id}/units/{unit.id}/rates",
            headers=_headers(owner_token), json=payload,
        )
        assert created.status_code == 201, created.text
        rate_id = created.json()["id"]
        assert float(created.json()["price_per_night"]) == 1400.0

        overlap = await client.post(
            f"/api/v1/lodging/{restaurant.id}/units/{unit.id}/rates",
            headers=_headers(owner_token),
            json={**payload, "name": "Otra", "start_date": (start + timedelta(days=1)).isoformat()},
        )
        assert overlap.status_code == 400

        deleted = await client.delete(
            f"/api/v1/lodging/{restaurant.id}/rates/{rate_id}",
            headers=_headers(owner_token),
        )
        assert deleted.status_code == 204

    async def test_non_owner_cannot_manage(self, client, lodging, other_token):
        restaurant, _ = lodging
        resp = await client.get(
            f"/api/v1/lodging/{restaurant.id}/units",
            headers=_headers(other_token),
        )
        assert resp.status_code == 403

    async def test_owner_booking_status_flow(self, client, lodging, owner_token, customer_token):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=9)
        check_out = check_in + timedelta(days=1)
        created = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert created.status_code == 201
        booking_id = created.json()["id"]

        checked = await client.patch(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}",
            headers=_headers(owner_token),
            json={"status": "checked_in"},
        )
        assert checked.status_code == 200
        assert checked.json()["status"] == "checked_in"

        out = await client.patch(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}",
            headers=_headers(owner_token),
            json={"status": "checked_out"},
        )
        assert out.status_code == 200
        assert out.json()["status"] == "checked_out"
        assert out.json()["payment_status"] == "paid"

        bookings = await client.get(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(owner_token),
        )
        assert bookings.status_code == 200
        assert any(row["id"] == booking_id for row in bookings.json())

    async def test_guest_can_review_after_checkout(
        self, client, lodging, owner_token, customer_token, monkeypatch,
    ):
        from app.services import push_service

        scheduled = []
        monkeypatch.setattr(
            push_service,
            "schedule_business_review",
            lambda review_id, source="order": scheduled.append((str(review_id), source)),
        )
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=60)
        check_out = check_in + timedelta(days=2)
        created = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped Reseña",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert created.status_code == 201, created.text
        booking_id = created.json()["id"]

        early = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}/review",
            headers=_headers(customer_token),
            json={"rating": 5, "comment": "Muy pronto"},
        )
        assert early.status_code == 400

        await client.patch(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}",
            headers=_headers(owner_token),
            json={"status": "checked_out"},
        )
        review = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}/review",
            headers=_headers(customer_token),
            json={
                "rating": 5,
                "comment": "Excelente estancia",
                "photos": ["/static/uploads/habitacion.webp"],
            },
        )
        assert review.status_code == 201, review.text
        assert review.json()["rating"] == 5
        assert review.json()["author"].startswith("Huésped")
        assert review.json()["photos"] == ["/static/uploads/habitacion.webp"]
        lodging_review_id = review.json()["id"]
        assert scheduled == [(lodging_review_id, "lodging")]

        denied_attend = await client.post(
            f"/api/v1/lodging/{restaurant.id}/reviews/{lodging_review_id}/attend",
            headers=_headers(customer_token),
        )
        assert denied_attend.status_code == 403
        attended = await client.post(
            f"/api/v1/lodging/{restaurant.id}/reviews/{lodging_review_id}/attend",
            headers=_headers(owner_token),
        )
        assert attended.status_code == 200, attended.text
        assert attended.json()["attended_at"] is not None
        reopened = await client.delete(
            f"/api/v1/lodging/{restaurant.id}/reviews/{lodging_review_id}/attend",
            headers=_headers(owner_token),
        )
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["attended_at"] is None

        duplicate = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}/review",
            headers=_headers(customer_token),
            json={"rating": 4},
        )
        assert duplicate.status_code == 400

        listing = await client.get(f"/api/v1/lodging/{restaurant.id}/reviews")
        assert listing.status_code == 200
        assert len(listing.json()) == 1
        assert listing.json()[0]["comment"] == "Excelente estancia"
        assert listing.json()[0]["photos"] == ["/static/uploads/habitacion.webp"]

        replied = await client.post(
            f"/api/v1/lodging/{restaurant.id}/reviews/{lodging_review_id}/reply",
            headers=_headers(owner_token),
            json={"reply": "Gracias por hospedarte con nosotros"},
        )
        assert replied.status_code == 200, replied.text
        assert replied.json()["reply"] == "Gracias por hospedarte con nosotros"
        assert replied.json()["attended_at"] is not None

        listing = await client.get(f"/api/v1/lodging/{restaurant.id}/reviews")
        assert listing.json()[0]["reply"] == "Gracias por hospedarte con nosotros"
        assert listing.json()[0]["attended_at"] is not None

        detail = await client.get(f"/api/v1/lodging/{restaurant.id}")
        assert detail.status_code == 200
        assert detail.json()["review_summary"]["count"] == 1
        assert detail.json()["review_summary"]["average"] == 5.0

        mine = await client.get(
            "/api/v1/lodging/my-bookings",
            headers=_headers(customer_token),
        )
        row = next(item for item in mine.json() if item["id"] == booking_id)
        assert row["review_rating"] == 5

    async def test_other_user_cannot_review_booking(
        self, client, lodging, owner_token, customer_token, other_token,
    ):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=70)
        created = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": (check_in + timedelta(days=1)).isoformat(),
                "adults": 2,
                "client_name": "Huésped Reservado",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        booking_id = created.json()["id"]
        await client.patch(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}",
            headers=_headers(owner_token),
            json={"status": "checked_out"},
        )
        denied = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}/review",
            headers=_headers(other_token),
            json={"rating": 1},
        )
        assert denied.status_code == 403

    async def test_earnings_include_lodging(
        self, client, lodging, owner_token, customer_token,
    ):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=25)
        check_out = check_in + timedelta(days=1)
        booking = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped Ganancias",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert booking.status_code == 201, booking.text
        earnings = await client.get(
            f"/api/v1/restaurants/{restaurant.id}/earnings",
            headers=_headers(owner_token),
        )
        assert earnings.status_code == 200, earnings.text
        data = earnings.json()
        assert float(data["lodging_total_sales"]) == 850.0
        assert float(data["lodging_total_client_fees"]) == 10.0
        assert float(data["lodging_total_business_fees"]) == 5.0
        assert float(data["lodging_total_net"]) == 845.0
        assert any(row["client_name"] == "Huésped Ganancias" for row in data["lodging_bookings"])

    async def test_client_can_cancel_and_dates_are_released(
        self, client, lodging, customer_token,
    ):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=30)
        check_out = check_in + timedelta(days=1)
        booking = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped Cancelación",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert booking.status_code == 201
        booking_id = booking.json()["id"]
        resp = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}/cancel",
            headers=_headers(customer_token),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "cancelled"

        availability = await client.get(
            f"/api/v1/lodging/{restaurant.id}/availability",
            params={"check_in": check_in.isoformat(), "check_out": check_out.isoformat(), "guests": 2},
        )
        assert availability.json()["units"][0]["available_quantity"] == 2

    async def test_client_checkin_blocks_later_no_show(
        self, client, lodging, owner_token, customer_token,
    ):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=35)
        check_out = check_in + timedelta(days=1)
        booking = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped Llegada",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert booking.status_code == 201
        booking_id = booking.json()["id"]
        checkin = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}/checkin",
            headers=_headers(customer_token),
        )
        assert checkin.status_code == 200
        assert checkin.json()["status"] == "checked_in"

        no_show = await client.patch(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}",
            headers=_headers(owner_token),
            json={"status": "no_show"},
        )
        assert no_show.status_code == 400
        assert "no-show" in no_show.json()["detail"].lower()

    async def test_cash_lodging_after_checkout_shows_business_debt(
        self, client, lodging, owner_token, customer_token,
    ):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=45)
        check_out = check_in + timedelta(days=1)
        booking = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped Efectivo",
                "payment_mode": "cash",
                "payment_method": "cash",
                "accept_terms": True,
            },
        )
        assert booking.status_code == 201
        await client.patch(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking.json()['id']}",
            headers=_headers(owner_token),
            json={"status": "checked_out"},
        )
        earnings = await client.get(
            f"/api/v1/restaurants/{restaurant.id}/earnings",
            headers=_headers(owner_token),
        )
        data = earnings.json()
        assert float(data["lodging_business_debt"]) == 15.0
        assert float(data["due_to_platform"]) == 15.0
        assert float(data["available_for_payout"]) == 0.0

    async def test_transfer_lodging_enters_payout(
        self, client, lodging, owner_token, customer_token,
    ):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=50)
        check_out = check_in + timedelta(days=1)
        booking = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "adults": 2,
                "client_name": "Huésped Transferencia",
                "payment_mode": "deposit",
                "payment_method": "transfer",
                "proof_url": "https://example.com/comprobante.pdf",
                "accept_terms": True,
            },
        )
        assert booking.status_code == 201, booking.text
        booking_id = booking.json()["id"]
        await client.patch(
            f"/api/v1/lodging/{restaurant.id}/bookings/{booking_id}",
            headers=_headers(owner_token),
            json={"status": "checked_out"},
        )
        earnings = await client.get(
            f"/api/v1/restaurants/{restaurant.id}/earnings",
            headers=_headers(owner_token),
        )
        data = earnings.json()
        assert float(data["lodging_credit_pending"]) == 165.0
        assert float(data["available_for_payout"]) == 165.0

        payout = await client.post(
            f"/api/v1/restaurants/{restaurant.id}/request-payout",
            headers=_headers(owner_token),
        )
        assert payout.status_code == 200, payout.text
        assert float(payout.json()["net_payout"]) == 165.0

        again = await client.post(
            f"/api/v1/restaurants/{restaurant.id}/request-payout",
            headers=_headers(owner_token),
        )
        assert again.status_code == 400

    async def _transfer_booking(self, client, restaurant, unit, customer_token, days=160):
        check_in = date.today() + timedelta(days=days)
        resp = await client.post(
            f"/api/v1/lodging/{restaurant.id}/bookings",
            headers=_headers(customer_token),
            json={
                "unit_id": str(unit.id),
                "quantity": 1,
                "check_in": check_in.isoformat(),
                "check_out": (check_in + timedelta(days=1)).isoformat(),
                "adults": 2,
                "client_name": "Huésped Transferencia",
                "payment_mode": "deposit",
                "payment_method": "transfer",
                "proof_url": "https://example.com/comprobante.pdf",
                "accept_terms": True,
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def test_transfer_booking_schedules_receipt_validation(
        self, client, lodging, customer_token, monkeypatch,
    ):
        from app.services import lodging_service

        restaurant, unit = lodging
        calls = []
        monkeypatch.setattr(
            lodging_service,
            "schedule_rental_validation",
            lambda booking_id: calls.append(str(booking_id)),
        )
        monkeypatch.setattr(lodging_service, "schedule_new_rental", lambda _bid: None)
        booking = await self._transfer_booking(
            client, restaurant, unit, customer_token, days=160
        )
        assert calls == [booking["id"]]

    async def test_receipt_validation_updates_lodging_payment(
        self, client, lodging, customer_token, monkeypatch, db_session,
    ):
        from types import SimpleNamespace

        from app.services import lodging_service
        from app.services import rental_payment_service as rps

        restaurant, unit = lodging
        monkeypatch.setattr(
            lodging_service, "schedule_rental_validation", lambda _bid: None
        )
        monkeypatch.setattr(lodging_service, "schedule_new_rental", lambda _bid: None)
        monkeypatch.setattr(rps, "async_session", lambda: db_session)
        captured = {}

        async def fake_create(
            db, entity_type, entity_id, file_url, expected_kind,
            expected_amount=None, expected_date=None,
            expected_recipient=None, plan_months=None,
        ):
            captured.update({
                "entity_type": entity_type,
                "entity_id": str(entity_id),
                "file_url": file_url,
                "expected_kind": expected_kind,
                "expected_amount": str(expected_amount),
            })
            return SimpleNamespace(status="high")

        monkeypatch.setattr(rps, "create_and_validate", fake_create)
        booking = await self._transfer_booking(
            client, restaurant, unit, customer_token, days=165
        )
        await rps._run_validation(booking["id"])

        assert captured["entity_type"] == "rental_payment"
        assert captured["expected_kind"] == "transfer_receipt"
        assert captured["entity_id"] == booking["id"]
        assert captured["file_url"] == "https://example.com/comprobante.pdf"
        assert float(captured["expected_amount"]) > 0

        mine = await client.get(
            "/api/v1/lodging/my-bookings", headers=_headers(customer_token)
        )
        row = next(item for item in mine.json() if item["id"] == booking["id"])
        assert row["receipt_status"] == "approved"
        assert row["payment_status"] == "deposit_paid"

    async def test_receipt_validation_review_keeps_lodging_pending(
        self, client, lodging, customer_token, monkeypatch, db_session,
    ):
        from types import SimpleNamespace

        from app.services import lodging_service
        from app.services import rental_payment_service as rps

        restaurant, unit = lodging
        monkeypatch.setattr(
            lodging_service, "schedule_rental_validation", lambda _bid: None
        )
        monkeypatch.setattr(lodging_service, "schedule_new_rental", lambda _bid: None)
        monkeypatch.setattr(rps, "async_session", lambda: db_session)

        async def fake_create(*args, **kwargs):
            return SimpleNamespace(status="review")

        monkeypatch.setattr(rps, "create_and_validate", fake_create)
        booking = await self._transfer_booking(
            client, restaurant, unit, customer_token, days=170
        )
        await rps._run_validation(booking["id"])

        mine = await client.get(
            "/api/v1/lodging/my-bookings", headers=_headers(customer_token)
        )
        row = next(item for item in mine.json() if item["id"] == booking["id"])
        assert row["receipt_status"] == "review"
        assert row["payment_status"] == "proof_review"

    async def test_owner_can_block_dates(self, client, lodging, owner_token):
        restaurant, unit = lodging
        check_in = date.today() + timedelta(days=12)
        check_out = check_in + timedelta(days=2)
        resp = await client.post(
            f"/api/v1/lodging/{restaurant.id}/blocks",
            headers=_headers(owner_token),
            json={
                "unit_id": str(unit.id),
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
                "quantity": 2,
                "notes": "Mantenimiento",
            },
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["is_block"] is True

        availability = await client.get(
            f"/api/v1/lodging/{restaurant.id}/availability",
            params={"check_in": check_in.isoformat(), "check_out": check_out.isoformat(), "guests": 2},
        )
        assert availability.json()["units"][0]["available_quantity"] == 0
