"""Cupones manuales de plataforma."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.coupon import Coupon
from app.models.coupon_redemption import CouponRedemption
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.coupon_service import evaluate_coupon


@pytest.fixture
async def admin_token(client, db_session):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": "Admin Cupones", "email": "admin-coupons@test.com", "password": "pass1234"},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    user = await db_session.get(User, uuid.UUID(decode_access_token(token)["sub"]))
    user.is_superuser = True
    await db_session.commit()
    return token


@pytest.fixture
async def normal_token(client):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": "Cliente Cupones", "email": "cliente-coupons@test.com", "password": "pass1234"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


@pytest.fixture
async def shop(db_session, normal_token):
    owner_id = decode_access_token(normal_token)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Tienda Cupones",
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
        price=100,
        is_available=True,
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(restaurant)
    await db_session.refresh(item)
    return restaurant, item


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


class TestPlatformCouponAdmin:
    async def test_only_superuser_can_create(self, client, normal_token):
        resp = await client.post(
            "/api/v1/admin/coupons",
            headers=_headers(normal_token),
            json={
                "discount_type": "fixed",
                "discount_value": 10,
                "quantity": 1,
            },
        )
        assert resp.status_code == 403

    async def test_create_single_and_multiple_codes(self, client, admin_token):
        single = await client.post(
            "/api/v1/admin/coupons",
            headers=_headers(admin_token),
            json={
                "code": "BIENVENIDA10",
                "discount_type": "fixed",
                "discount_value": 10,
                "max_uses_per_user": 1,
                "first_order_only": True,
                "quantity": 1,
            },
        )
        assert single.status_code == 201, single.text
        assert single.json()["coupons"][0]["code"] == "BIENVENIDA10"

        multiple = await client.post(
            "/api/v1/admin/coupons",
            headers=_headers(admin_token),
            json={
                "prefix": "VERANO",
                "discount_type": "percentage",
                "discount_value": 10,
                "quantity": 3,
            },
        )
        assert multiple.status_code == 201, multiple.text
        codes = {row["code"] for row in multiple.json()["coupons"]}
        assert len(codes) == 3
        assert all(code.startswith("VERANO-") for code in codes)

        duplicate = await client.post(
            "/api/v1/admin/coupons",
            headers=_headers(admin_token),
            json={
                "code": "BIENVENIDA10",
                "discount_type": "fixed",
                "discount_value": 10,
                "quantity": 1,
            },
        )
        assert duplicate.status_code == 409

        listed = await client.get(
            "/api/v1/admin/coupons", headers=_headers(admin_token)
        )
        assert listed.status_code == 200
        assert {row["code"] for row in listed.json()["coupons"]} >= codes | {"BIENVENIDA10"}


class TestCouponRules:
    async def test_first_order_only_rejects_prior_order(self, db_session, shop):
        restaurant, _item = shop
        coupon = Coupon(
            id=uuid.uuid4(),
            code="PRIMERA10",
            discount_type="fixed",
            discount_value=Decimal("10.00"),
            min_order_amount=Decimal("0.00"),
            max_uses=0,
            current_uses=0,
            is_active=True,
            first_order_only=True,
            max_uses_per_user=1,
        )
        db_session.add(coupon)
        user = User(
            name="Con Pedido",
            email="con-pedido@test.com",
            password_hash="x",
            is_active=True,
        )
        db_session.add(user)
        await db_session.flush()
        db_session.add(
            Order(
                user_id=user.id,
                restaurant_id=restaurant.id,
                status="delivered",
                subtotal=Decimal("100.00"),
                delivery_fee=Decimal("25.00"),
                total=Decimal("125.00"),
                delivery_address="Calle 1",
                delivery_location="SRID=4326;POINT(-99.13 19.43)",
                payment_method="cash",
                payment_status="paid",
                placed_at=datetime.now(timezone.utc),
                referral_credit_amount=Decimal("0.00"),
            )
        )
        await db_session.commit()

        _, _, error = await evaluate_coupon(
            db_session, "PRIMERA10", restaurant.id, Decimal("100.00"), user_id=user.id
        )
        assert error and "primera compra" in error.lower()

    async def test_max_uses_per_user(self, db_session, shop):
        restaurant, _item = shop
        coupon = Coupon(
            id=uuid.uuid4(),
            code="UNO10",
            discount_type="fixed",
            discount_value=Decimal("10.00"),
            min_order_amount=Decimal("0.00"),
            max_uses=0,
            current_uses=0,
            is_active=True,
            first_order_only=False,
            max_uses_per_user=1,
        )
        db_session.add(coupon)
        user = User(
            name="Sin Pedidos",
            email="sin-pedidos@test.com",
            password_hash="x",
            is_active=True,
        )
        db_session.add(user)
        await db_session.flush()
        order = Order(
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
            referral_credit_amount=Decimal("0.00"),
        )
        db_session.add(order)
        await db_session.flush()
        db_session.add(
            CouponRedemption(
                coupon_id=coupon.id,
                user_id=user.id,
                order_id=order.id,
                amount=Decimal("10.00"),
            )
        )
        await db_session.commit()

        _, _, error = await evaluate_coupon(
            db_session, "UNO10", restaurant.id, Decimal("100.00"), user_id=user.id
        )
        assert error and "máximo" in error.lower()


class TestCouponCheckout:
    async def test_order_records_redemption_and_cancel_removes_it(
        self, client, db_session, shop, normal_token,
    ):
        restaurant, item = shop
        coupon = Coupon(
            code="CHECKOUT10",
            discount_type="fixed",
            discount_value=Decimal("10.00"),
            min_order_amount=Decimal("0.00"),
            max_uses=10,
            current_uses=0,
            is_active=True,
            first_order_only=False,
            max_uses_per_user=1,
        )
        db_session.add(coupon)
        await db_session.commit()
        await db_session.refresh(coupon)

        created = await client.post(
            "/api/v1/orders",
            headers=_headers(normal_token),
            json={
                "restaurant_id": str(restaurant.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 1}],
                "delivery_address": "Calle 1",
                "delivery_location": {"lat": 19.43, "lng": -99.13},
                "payment_method": "cash",
                "coupon_code": "CHECKOUT10",
            },
        )
        assert created.status_code == 201, created.text
        order_id = created.json()["id"]
        await db_session.refresh(coupon)
        assert coupon.current_uses == 1
        redemption = await db_session.scalar(
            select(CouponRedemption).where(
                CouponRedemption.coupon_id == coupon.id,
                CouponRedemption.order_id == uuid.UUID(order_id),
            )
        )
        assert redemption is not None
        assert redemption.amount == Decimal("10.00")

        cancelled = await client.post(
            f"/api/v1/orders/{order_id}/cancel",
            headers=_headers(normal_token),
            json={"reason": "Prueba"},
        )
        assert cancelled.status_code == 200, cancelled.text
        await db_session.refresh(coupon)
        assert coupon.current_uses == 0
        redemption = await db_session.scalar(
            select(CouponRedemption).where(
                CouponRedemption.coupon_id == coupon.id,
                CouponRedemption.order_id == uuid.UUID(order_id),
            )
        )
        assert redemption is None
