"""Membresías de envío y validación de pagos."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.membership_plan import MembershipPlan
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User
from app.models.user_membership import MembershipDeliveryUse, UserMembership
from app.services import membership_service


@pytest.fixture
async def plan(db_session):
    plan = MembershipPlan(
        id=uuid.uuid4(),
        name="Plan Test",
        description="Plan de prueba",
        price=Decimal("49.00"),
        period_days=30,
        free_deliveries=1,
        max_per_day=1,
        max_delivery_fee=Decimal("25.00"),
        discount_percent=Decimal("0"),
        max_discount_per_period=Decimal("0"),
        min_order_amount=Decimal("150.00"),
        max_distance_km=Decimal("6.00"),
        is_active=True,
    )
    db_session.add(plan)
    await db_session.commit()
    await db_session.refresh(plan)
    return plan


@pytest.fixture
async def customer(client):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": "Cliente Membresía", "email": "membership@test.com", "password": "pass1234"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


@pytest.fixture
async def shop(db_session, customer):
    owner_id = decode_access_token(customer)["sub"]
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Tienda Membresía",
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_radius_m=5000,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Producto",
        price=100,
        is_available=True,
    )
    db_session.add_all([restaurant, item])
    await db_session.commit()
    await db_session.refresh(restaurant)
    await db_session.refresh(item)
    return restaurant, item


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


async def _active_membership(db_session, user_id, plan):
    membership = UserMembership(
        user_id=user_id,
        plan_id=plan.id,
        status="active",
        starts_at=datetime.now(timezone.utc) - timedelta(days=1),
        ends_at=datetime.now(timezone.utc) + timedelta(days=29),
        deliveries_used=0,
        price_paid=plan.price,
        receipt_status="approved",
    )
    membership.plan = plan
    db_session.add(membership)
    await db_session.commit()
    await db_session.refresh(membership)
    return membership


class TestMembershipPurchase:
    async def test_plans_expose_discount_cap(self, client, plan):
        resp = await client.get("/api/v1/memberships/plans")
        assert resp.status_code == 200
        plans = resp.json()["plans"]
        assert plans
        assert "max_discount_per_period" in plans[0]

    async def test_purchase_activates_when_apicep_confirms(
        self, client, db_session, customer, plan, monkeypatch,
    ):
        captured = {}

        async def fake_validate(
            db, entity_type, entity_id, file_url, expected_kind,
            expected_amount=None, expected_date=None, **kwargs,
        ):
            captured.update({
                "entity_type": entity_type,
                "entity_id": str(entity_id),
                "expected_kind": expected_kind,
                "expected_amount": str(expected_amount),
            })
            return SimpleNamespace(status="high")

        monkeypatch.setattr(membership_service, "create_and_validate", fake_validate)
        resp = await client.post(
            "/api/v1/memberships/purchase",
            headers=_headers(customer),
            json={"plan_id": str(plan.id), "proof_url": "https://example.com/pago.pdf"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "active"
        assert captured["entity_type"] == "membership_payment"
        assert captured["expected_kind"] == "transfer_receipt"
        assert captured["expected_amount"] == "49.00"

    async def test_purchase_goes_to_review_and_admin_can_activate(
        self, client, db_session, customer, plan, monkeypatch,
    ):
        async def fake_validate(*args, **kwargs):
            return SimpleNamespace(status="review")

        monkeypatch.setattr(membership_service, "create_and_validate", fake_validate)
        resp = await client.post(
            "/api/v1/memberships/purchase",
            headers=_headers(customer),
            json={"plan_id": str(plan.id), "proof_url": "https://example.com/pago.pdf"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "pending_review"

        membership = await db_session.get(UserMembership, uuid.UUID(data["membership_id"]))
        record = SimpleNamespace(entity_id=membership.id)
        await membership_service.sync_receipt(db_session, record, True)
        await db_session.refresh(membership)
        assert membership.status == "active"
        assert membership.receipt_status == "approved"


class TestMembershipDelivery:
    async def test_preview_and_apply_delivery_once_per_day(
        self, db_session, customer, plan,
    ):
        user = await db_session.get(User, uuid.UUID(decode_access_token(customer)["sub"]))
        membership = await _active_membership(db_session, user.id, plan)

        found, covered = await membership_service.preview_delivery(
            db_session, user, Decimal("200.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert found is not None
        assert covered == Decimal("25.00")

        order = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            restaurant_id=uuid.uuid4(),
            status="pending",
            subtotal=Decimal("200.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("225.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="pending",
            placed_at=datetime.now(timezone.utc),
            referral_credit_amount=Decimal("0.00"),
            membership_discount=Decimal("0.00"),
        )
        # La orden necesita un restaurante real por la FK.
        from app.models.restaurant import Restaurant as R
        restaurant = await db_session.get(R, order.restaurant_id)
        if not restaurant:
            order.restaurant_id = None  # no aplica: creamos uno mínimo
            r = R(
                id=uuid.uuid4(), name="R", owner_id=user.id,
                location="SRID=4326;POINT(-99.13 19.43)", address="Calle 1",
                is_open=True, status="active",
                affiliation_expires_at=date.today() + timedelta(days=30),
            )
            db_session.add(r)
            await db_session.flush()
            order.restaurant_id = r.id
        db_session.add(order)
        await db_session.flush()

        covered = await membership_service.apply_delivery(
            db_session, user, order, Decimal("200.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert covered == Decimal("25.00")
        assert order.membership_discount == Decimal("25.00")
        await db_session.commit()
        await db_session.refresh(membership)
        assert membership.deliveries_used == 1

        again, again_covered = await membership_service.preview_delivery(
            db_session, user, Decimal("200.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert again is None
        assert again_covered == Decimal("0.00")

        restored = await membership_service.restore_delivery(db_session, order)
        await db_session.commit()
        await db_session.refresh(membership)
        assert restored == Decimal("25.00")
        assert membership.deliveries_used == 0

    async def test_percent_discount_respects_period_cap(
        self, db_session, customer, shop,
    ):
        user = await db_session.get(
            User, uuid.UUID(decode_access_token(customer)["sub"])
        )
        restaurant, _item = shop
        capped_plan = MembershipPlan(
            id=uuid.uuid4(),
            name="Plan Tope Test",
            description="Plan con tope de descuento",
            price=Decimal("149.00"),
            period_days=30,
            free_deliveries=6,
            max_per_day=10,
            max_delivery_fee=Decimal("25.00"),
            discount_percent=Decimal("5"),
            max_discount_per_period=Decimal("15.00"),
            min_order_amount=Decimal("150.00"),
            max_distance_km=Decimal("6.00"),
            is_active=True,
        )
        db_session.add(capped_plan)
        await db_session.commit()
        await db_session.refresh(capped_plan)
        membership = await _active_membership(db_session, user.id, capped_plan)

        found, covered = await membership_service.preview_delivery(
            db_session, user, Decimal("500.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert found is not None
        assert covered == Decimal("40.00")

        order = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            restaurant_id=restaurant.id,
            status="pending",
            subtotal=Decimal("500.00"),
            delivery_fee=Decimal("25.00"),
            total=Decimal("490.00"),
            delivery_address="Calle 1",
            delivery_location="SRID=4326;POINT(-99.13 19.43)",
            payment_method="cash",
            payment_status="pending",
            placed_at=datetime.now(timezone.utc),
            referral_credit_amount=Decimal("0.00"),
            membership_discount=Decimal("0.00"),
        )
        db_session.add(order)
        await db_session.flush()
        applied = await membership_service.apply_delivery(
            db_session, user, order, Decimal("500.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert applied == Decimal("40.00")
        assert order.membership_discount == Decimal("40.00")
        await db_session.commit()

        summary = await membership_service.membership_summary(db_session, user)
        assert summary["max_discount_per_period"] == "15.00"
        assert summary["discount_used"] == "15.00"
        assert summary["discount_remaining"] == "0.00"

        found, covered = await membership_service.preview_delivery(
            db_session, user, Decimal("200.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert found is not None
        assert covered == Decimal("25.00")

        restored = await membership_service.restore_delivery(db_session, order)
        assert restored == Decimal("25.00")
        await db_session.commit()

        found, covered = await membership_service.preview_delivery(
            db_session, user, Decimal("200.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert found is not None
        assert covered == Decimal("35.00")

    async def test_limits_min_order_and_distance(self, db_session, customer, plan):
        user = await db_session.get(User, uuid.UUID(decode_access_token(customer)["sub"]))
        await _active_membership(db_session, user.id, plan)
        _, covered = await membership_service.preview_delivery(
            db_session, user, Decimal("100.00"), Decimal("25.00"), 3.0,
            platform_delivery=True,
        )
        assert covered == Decimal("0.00")
        _, covered = await membership_service.preview_delivery(
            db_session, user, Decimal("200.00"), Decimal("25.00"), 10.0,
            platform_delivery=True,
        )
        assert covered == Decimal("0.00")
        _, covered = await membership_service.preview_delivery(
            db_session, user, Decimal("200.00"), Decimal("25.00"), 3.0,
            platform_delivery=False,
        )
        assert covered == Decimal("0.00")
