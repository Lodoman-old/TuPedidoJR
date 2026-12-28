"""Tests for rating the restaurant and the courier separately."""

import uuid
from datetime import date, timedelta

import pytest
from httpx import AsyncClient

from app.core.constants import OrderStatus
from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.restaurant_user import RestaurantUser
from app.services import push_service


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def customer_token(client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Cliente Reseñas", "email": "cliente-resenas@test.com", "password": "pass1234",
    })
    return resp.json()["access_token"]


@pytest.fixture
async def owner_token(client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Dueño Reseñas", "email": "dueno-resenas@test.com", "password": "pass1234",
    })
    return resp.json()["access_token"]


@pytest.fixture
async def courier(db_session, client: AsyncClient):
    resp = await client.post("/api/v1/auth/register", json={
        "name": "Repartidor Reseñas", "email": "repartidor-resenas@test.com", "password": "pass1234",
    })
    payload = decode_access_token(resp.json()["access_token"])
    dp = DeliveryPerson(
        user_id=payload["sub"],
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
    )
    db_session.add(dp)
    await db_session.commit()
    await db_session.refresh(dp)
    return dp


@pytest.fixture
async def restaurant(db_session, owner_token):
    payload = decode_access_token(owner_token)
    rid = uuid.uuid4()
    resto = Restaurant(
        id=rid, name="Resto Reseñas", owner_id=payload["sub"],
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1", is_open=True, rating=4.0,
        delivery_radius_m=5000, delivery_fee=15.00,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    item = MenuItem(
        id=uuid.uuid4(), restaurant_id=rid, name="Platillo",
        price=50.00, preparation_time_min=5, is_available=True,
    )
    db_session.add(resto)
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(resto)
    await db_session.refresh(item)
    return resto, item


class TestOrderReviews:
    async def test_restaurant_and_courier_reviews_separately(
        self, client: AsyncClient, db_session, customer_token, owner_token, restaurant, courier,
    ):
        resto, item = restaurant
        created = await client.post(
            "/api/v1/orders",
            json={
                "restaurant_id": str(resto.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                "delivery_address": "Calle 1",
                "delivery_location": {"lat": 20.6449, "lng": -100.9945},
                "payment_method": "cash",
            },
            headers=_headers(customer_token),
        )
        assert created.status_code == 201, created.text
        order_id = created.json()["id"]

        order = await db_session.get(Order, uuid.UUID(order_id))
        order.status = OrderStatus.DELIVERED
        order.delivery_person_id = courier.id
        await db_session.commit()

        restaurant_review = await client.post(
            "/api/v1/reviews",
            json={
                "order_id": order_id,
                "restaurant_id": str(resto.id),
                "rating": 5,
                "comment": "Excelente comida",
                "photos": ["/static/uploads/foto1.webp", "/static/uploads/foto2.webp"],
            },
            headers=_headers(customer_token),
        )
        assert restaurant_review.status_code == 201, restaurant_review.text
        review_id = restaurant_review.json()["id"]
        assert len(restaurant_review.json()["photos"]) == 2

        courier_review = await client.post(
            "/api/v1/reviews",
            json={
                "order_id": order_id,
                "delivery_person_id": str(courier.id),
                "rating": 4,
                "comment": "Llegó bien",
            },
            headers=_headers(customer_token),
        )
        assert courier_review.status_code == 201, courier_review.text

        duplicate = await client.post(
            "/api/v1/reviews",
            json={
                "order_id": order_id,
                "restaurant_id": str(resto.id),
                "rating": 3,
            },
            headers=_headers(customer_token),
        )
        assert duplicate.status_code == 400

        listed = await client.get(
            f"/api/v1/reviews/order/{order_id}",
            headers=_headers(customer_token),
        )
        assert listed.status_code == 200
        data = listed.json()
        assert len(data) == 2
        assert any(row["restaurant_id"] for row in data)
        assert any(row["delivery_person_id"] for row in data)

        denied = await client.post(
            f"/api/v1/reviews/{review_id}/reply",
            json={"reply": "Gracias por tu visita"},
            headers=_headers(customer_token),
        )
        assert denied.status_code == 403

        replied = await client.post(
            f"/api/v1/reviews/{review_id}/reply",
            json={"reply": "Gracias por tu visita"},
            headers=_headers(owner_token),
        )
        assert replied.status_code == 200, replied.text
        assert replied.json()["reply"] == "Gracias por tu visita"
        assert replied.json()["replied_at"] is not None

        public = await client.get(f"/api/v1/reviews/restaurant/{resto.id}")
        assert public.status_code == 200
        row = public.json()[0]
        assert row["photos"] == [
            "/static/uploads/foto1.webp",
            "/static/uploads/foto2.webp",
        ]
        assert row["reply"] == "Gracias por tu visita"
        assert row["attended_at"] is not None
        assert row["author"]


class TestBusinessReviewAlerts:
    async def _review_order(
        self, client, db_session, customer_token, resto, item, courier, rating, comment
    ):
        created = await client.post(
            "/api/v1/orders",
            json={
                "restaurant_id": str(resto.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                "delivery_address": "Calle 1",
                "delivery_location": {"lat": 20.6449, "lng": -100.9945},
                "payment_method": "cash",
            },
            headers=_headers(customer_token),
        )
        assert created.status_code == 201, created.text
        order_id = created.json()["id"]
        order = await db_session.get(Order, uuid.UUID(order_id))
        order.status = OrderStatus.DELIVERED
        order.delivery_person_id = courier.id
        await db_session.commit()
        review = await client.post(
            "/api/v1/reviews",
            json={
                "order_id": order_id,
                "restaurant_id": str(resto.id),
                "rating": rating,
                "comment": comment,
            },
            headers=_headers(customer_token),
        )
        assert review.status_code == 201, review.text
        return review.json()

    async def test_low_rating_alerts_management_and_attend_flow(
        self, client: AsyncClient, db_session, customer_token, owner_token, restaurant, courier,
        monkeypatch,
    ):
        resto, item = restaurant
        owner_id = uuid.UUID(decode_access_token(owner_token)["sub"])
        manager = await client.post(
            "/api/v1/auth/register",
            json={"name": "Encargada Reseñas", "email": "encargada-resenas@test.com", "password": "pass1234"},
        )
        staff = await client.post(
            "/api/v1/auth/register",
            json={"name": "Personal Reseñas", "email": "personal-resenas@test.com", "password": "pass1234"},
        )
        manager_token = manager.json()["access_token"]
        staff_token = staff.json()["access_token"]
        manager_id = uuid.UUID(decode_access_token(manager_token)["sub"])
        staff_id = uuid.UUID(decode_access_token(staff_token)["sub"])
        db_session.add_all([
            RestaurantUser(
                restaurant_id=resto.id, user_id=manager_id, role="manager", is_active=True
            ),
            RestaurantUser(
                restaurant_id=resto.id, user_id=staff_id, role="staff", is_active=True
            ),
        ])
        await db_session.commit()

        scheduled = []
        monkeypatch.setattr(
            push_service,
            "schedule_business_review",
            lambda review_id, source="order": scheduled.append((str(review_id), source)),
        )
        low = await self._review_order(
            client, db_session, customer_token, resto, item, courier, 2, "Llegó muy tarde y frío"
        )
        assert scheduled == [(low["id"], "order")]
        assert low["attended_at"] is None

        sent = []

        async def fake_send(db, user_id, title, body, data=None, style=None):
            sent.append({
                "user_id": user_id,
                "title": title,
                "body": body,
                "data": data,
                "style": style,
            })
            return {"sent": 1}

        monkeypatch.setattr(push_service, "send_to_user", fake_send)
        await push_service.notify_business_review(low["id"])
        assert {row["user_id"] for row in sent} == {owner_id, manager_id}
        assert all(row["style"] == "red" for row in sent)
        assert all("Reseña baja (2★)" in row["title"] for row in sent)
        assert all("Llegó muy tarde y frío" in row["body"] for row in sent)
        assert all(row["data"]["type"] == "business_review" for row in sent)
        assert all(row["data"]["restaurant_id"] == str(resto.id) for row in sent)
        assert all(row["data"]["url"].endswith("#reviewsSection") for row in sent)

        denied_customer = await client.post(
            f"/api/v1/reviews/{low['id']}/attend", headers=_headers(customer_token)
        )
        assert denied_customer.status_code == 403
        denied_staff = await client.post(
            f"/api/v1/reviews/{low['id']}/attend", headers=_headers(staff_token)
        )
        assert denied_staff.status_code == 403

        attended = await client.post(
            f"/api/v1/reviews/{low['id']}/attend", headers=_headers(manager_token)
        )
        assert attended.status_code == 200, attended.text
        assert attended.json()["attended_at"] is not None
        listing = await client.get(f"/api/v1/reviews/restaurant/{resto.id}")
        assert listing.json()[0]["attended_at"] is not None

        reopened = await client.delete(
            f"/api/v1/reviews/{low['id']}/attend", headers=_headers(manager_token)
        )
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["attended_at"] is None

        attended_again = await client.post(
            f"/api/v1/reviews/{low['id']}/attend", headers=_headers(owner_token)
        )
        assert attended_again.status_code == 200
        replied = await client.post(
            f"/api/v1/reviews/{low['id']}/reply",
            json={"reply": "Lamentamos lo ocurrido, ya lo estamos revisando."},
            headers=_headers(owner_token),
        )
        assert replied.status_code == 200, replied.text
        assert replied.json()["attended_at"] is not None

        sent.clear()
        high = await self._review_order(
            client, db_session, customer_token, resto, item, courier, 5, "Todo excelente"
        )
        await push_service.notify_business_review(high["id"])
        alerts = [row for row in sent if (row["data"] or {}).get("type") == "business_review"]
        assert len(alerts) == 2, alerts
        assert all(row["style"] == "green" for row in alerts)
        assert all("Nueva reseña (5★)" in row["title"] for row in alerts)
        assert all("Todo excelente" in row["body"] for row in alerts)
