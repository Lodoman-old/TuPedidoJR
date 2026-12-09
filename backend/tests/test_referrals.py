"""Pruebas del crédito de referidos."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User
from app.models.user_credit import UserCredit
from app.services import referral_service
from app.services.loyalty_service import award_on_delivery


@pytest.fixture
async def customer_token(client):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": "Cliente Crédito", "email": "credito@test.com", "password": "pass1234"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


@pytest.fixture
async def shop(db_session, customer_token):
    owner_id = decode_access_token(customer_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Tienda Crédito",
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_radius_m=5000,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Producto",
        price=50,
        is_available=True,
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(restaurant)
    await db_session.refresh(item)
    return restaurant, item


async def _add_credit(db_session, user_id, amount="10.00"):
    credit = UserCredit(
        user_id=user_id,
        amount=Decimal(amount),
        remaining_amount=Decimal(amount),
        kind="referral_referee",
        status="active",
        expires_at=datetime.now(timezone.utc) + timedelta(days=90),
    )
    db_session.add(credit)
    await db_session.commit()
    await db_session.refresh(credit)
    return credit


class TestReferralCredits:
    async def test_awards_credit_to_both_on_first_delivery(
        self, db_session, shop,
    ):
        restaurant, _item = shop
        referrer = User(
            name="Padrino",
            email="padrino@test.com",
            password_hash="x",
            is_active=True,
            referral_code="PADRINO1",
        )
        referred = User(
            name="Ahijado",
            email="ahijado@test.com",
            password_hash="x",
            is_active=True,
            referral_code="AHIJADO1",
            referred_by=referrer.id if referrer.id else None,
        )
        db_session.add_all([referrer, referred])
        await db_session.flush()
        referred.referred_by = referrer.id
        order = Order(
            user_id=referred.id,
            restaurant_id=restaurant.id,
            status="delivered",
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("130.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="paid",
            placed_at=datetime.now(timezone.utc),
            points_awarded=False,
            referral_credit_amount=Decimal("0.00"),
        )
        db_session.add(order)
        await db_session.commit()

        await award_on_delivery(db_session, order)
        await db_session.commit()

        credits = (
            await db_session.execute(
                select(UserCredit).where(
                    UserCredit.user_id.in_((referrer.id, referred.id))
                )
            )
        ).scalars().all()
        assert len(credits) == 2
        assert {credit.kind for credit in credits} == {
            "referral_referrer",
            "referral_referee",
        }
        assert all(credit.amount == Decimal("10.00") for credit in credits)
        assert all(credit.status == "active" for credit in credits)

        # Segundo llamado: no duplica.
        await award_on_delivery(db_session, order)
        await db_session.commit()
        again = (
            await db_session.execute(
                select(UserCredit).where(
                    UserCredit.user_id.in_((referrer.id, referred.id))
                )
            )
        ).scalars().all()
        assert len(again) == 2

    async def test_credit_applies_once_per_order_and_respects_cap(
        self, db_session, shop,
    ):
        restaurant, _item = shop
        user = User(
            name="Usuario Crédito",
            email="user-credit@test.com",
            password_hash="x",
            is_active=True,
        )
        db_session.add(user)
        await db_session.commit()
        await _add_credit(db_session, user.id, "10.00")

        order_one = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            restaurant_id=restaurant.id,
            status="pending",
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("130.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="pending",
            placed_at=datetime.now(timezone.utc),
            referral_credit_amount=Decimal("0.00"),
        )
        db_session.add(order_one)
        await db_session.commit()

        amount = await referral_service.apply_credit(
            db_session, user, order_one, cap=Decimal("130.00")
        )
        assert amount == Decimal("10.00")
        order_one.referral_credit_amount = amount
        await db_session.commit()

        # Un segundo pedido ya no toma otro crédito si solo hay uno.
        order_two = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            restaurant_id=restaurant.id,
            status="pending",
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("130.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="pending",
            placed_at=datetime.now(timezone.utc),
            referral_credit_amount=Decimal("0.00"),
        )
        db_session.add(order_two)
        await db_session.commit()
        second = await referral_service.apply_credit(
            db_session, user, order_two, cap=Decimal("130.00")
        )
        assert second == Decimal("0.00")

        # El tope por pedido manda si el total es menor.
        await _add_credit(db_session, user.id, "10.00")
        order_three = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            restaurant_id=restaurant.id,
            status="pending",
            subtotal=Decimal("5.00"),
            delivery_fee=Decimal("0.00"),
            total=Decimal("5.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="pending",
            placed_at=datetime.now(timezone.utc),
            referral_credit_amount=Decimal("0.00"),
        )
        db_session.add(order_three)
        await db_session.commit()
        third = await referral_service.apply_credit(
            db_session, user, order_three, cap=Decimal("5.00")
        )
        assert third == Decimal("5.00")

    async def test_credit_restored_when_order_cancelled(self, db_session, shop):
        restaurant, _item = shop
        user = User(
            name="Usuario Cancelación",
            email="cancel-credit@test.com",
            password_hash="x",
            is_active=True,
        )
        db_session.add(user)
        await db_session.commit()
        credit = await _add_credit(db_session, user.id, "10.00")
        order = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            restaurant_id=restaurant.id,
            status="pending",
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("125.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="pending",
            placed_at=datetime.now(timezone.utc),
            referral_credit_amount=Decimal("10.00"),
        )
        db_session.add(order)
        await db_session.commit()
        credit.remaining_amount = Decimal("0.00")
        credit.status = "used"
        credit.used_order_id = order.id
        await db_session.commit()

        restored = await referral_service.restore_credit(db_session, order)
        await db_session.commit()
        await db_session.refresh(credit)
        assert restored == Decimal("10.00")
        assert credit.remaining_amount == Decimal("10.00")
        assert credit.status == "active"
        assert credit.used_order_id is None

    async def test_guest_has_no_credit(self, db_session):
        guest = User(
            name="Invitado",
            email="guest-credit@test.com",
            password_hash="x",
            is_active=True,
            is_guest=True,
        )
        db_session.add(guest)
        await db_session.commit()
        amount = await referral_service.preview_credit(
            db_session, guest, Decimal("100.00")
        )
        assert amount == Decimal("0.00")

    async def test_credit_awarded_when_loyalty_is_disabled(self, db_session, shop):
        from app.models.setting import Setting

        restaurant, _item = shop
        db_session.add(Setting(key="LOYALTY_ENABLED", value="false"))
        await db_session.commit()
        referrer = User(
            name="Padrino Sin Puntos",
            email="padrino-nopoints@test.com",
            password_hash="x",
            is_active=True,
            referral_code="PADRINO2",
        )
        referred = User(
            name="Ahijado Sin Puntos",
            email="ahijado-nopoints@test.com",
            password_hash="x",
            is_active=True,
        )
        db_session.add_all([referrer, referred])
        await db_session.flush()
        referred.referred_by = referrer.id
        order = Order(
            user_id=referred.id,
            restaurant_id=restaurant.id,
            status="delivered",
            subtotal=Decimal("100.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("130.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="paid",
            placed_at=datetime.now(timezone.utc),
            points_awarded=False,
            referral_credit_amount=Decimal("0.00"),
        )
        db_session.add(order)
        await db_session.commit()

        await award_on_delivery(db_session, order)
        await db_session.commit()
        credits = (
            await db_session.execute(
                select(UserCredit).where(
                    UserCredit.user_id.in_((referrer.id, referred.id))
                )
            )
        ).scalars().all()
        assert len(credits) == 2
        assert all(credit.status == "active" for credit in credits)

    async def test_summary_generates_missing_referral_code(self, db_session):
        user = User(
            name="Sin Código",
            email="sin-codigo@test.com",
            password_hash="x",
            is_active=True,
            referral_code=None,
        )
        db_session.add(user)
        await db_session.commit()
        data = await referral_service.referral_summary(db_session, user)
        assert data["referral_code"]
        assert data["referral_link"]
        assert f"ref={data['referral_code']}" in data["referral_link"]


class TestReferralCheckout:
    async def test_order_applies_and_cancellation_restores_credit(
        self, client, db_session, customer_token, shop,
    ):
        restaurant, item = shop
        user_id = uuid.UUID(decode_access_token(customer_token)["sub"])
        await _add_credit(db_session, user_id, "10.00")

        created = await client.post(
            "/api/v1/orders",
            headers={"Authorization": f"Bearer {customer_token}"},
            json={
                "restaurant_id": str(restaurant.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                "delivery_address": "Calle 1",
                "delivery_location": {"lat": 19.43, "lng": -99.13},
                "payment_method": "cash",
            },
        )
        assert created.status_code == 201, created.text
        data = created.json()
        assert float(data["referral_credit_amount"]) == 10.0
        # 50 producto + 25 envío + 5 servicio - 10 crédito = 70.
        assert float(data["total"]) == 70.0

        credit = await db_session.scalar(
            select(UserCredit).where(UserCredit.user_id == user_id)
        )
        assert credit.status == "used"
        assert credit.remaining_amount == Decimal("0.00")

        cancelled = await client.post(
            f"/api/v1/orders/{data['id']}/cancel",
            headers={"Authorization": f"Bearer {customer_token}"},
            json={"reason": "Prueba"},
        )
        assert cancelled.status_code == 200, cancelled.text
        await db_session.refresh(credit)
        assert credit.status == "active"
        assert credit.remaining_amount == Decimal("10.00")
