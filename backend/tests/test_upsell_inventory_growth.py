"""Venta cruzada, alertas de inventario y métricas de crecimiento."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.analytics_event import AnalyticsEvent
from app.models.anonymous_cart import AnonymousCart
from app.models.membership_plan import MembershipPlan
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User
from app.models.user_membership import UserMembership
from app.services import cart_service


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    return token, uuid.UUID(decode_access_token(token)["sub"])


async def _restaurant(db_session, owner_id, **extra):
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Resto Growth",
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
        **extra,
    )
    db_session.add(restaurant)
    await db_session.commit()
    await db_session.refresh(restaurant)
    return restaurant


async def test_menu_item_upsell_flag_create_and_update(client, db_session):
    token, owner_id = await _register(
        client, "Owner Upsell", "owner-upsell@test.com"
    )
    restaurant = await _restaurant(db_session, owner_id)
    created = await client.post(
        f"/api/v1/restaurants/{restaurant.id}/menu",
        headers=_headers(token),
        json={
            "name": "Refresco",
            "price": 25,
            "is_upsell": True,
        },
    )
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["is_upsell"] is True
    item = await db_session.get(MenuItem, uuid.UUID(data["id"]))
    assert item.is_upsell is True

    public = await client.get(f"/api/v1/restaurants/{restaurant.id}")
    assert public.status_code == 200
    menu_item = next(
        row for row in public.json()["menu"] if row["id"] == data["id"]
    )
    assert menu_item["is_upsell"] is True

    updated = await client.patch(
        f"/api/v1/restaurants/{restaurant.id}/menu/{data['id']}",
        headers=_headers(token),
        json={"is_upsell": False},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["is_upsell"] is False


async def test_manual_low_stock_sends_email_fallback(
    client, db_session, monkeypatch
):
    token, owner_id = await _register(
        client, "Owner Inventario", "owner-inventario@test.com"
    )
    restaurant = await _restaurant(
        db_session, owner_id, inventory_enabled=True
    )
    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name="Taco de pastor",
        price=Decimal("20.00"),
        is_available=True,
        stock_quantity=10,
        low_stock_threshold=2,
    )
    db_session.add(item)
    await db_session.commit()

    async def fake_push(*args, **kwargs):
        return {"sent": 0, "failed": 0, "deactivated": 0}

    email_calls = []

    async def fake_email(
        db, to, name, restaurant_name, item_name, stock, threshold, menu_url
    ):
        email_calls.append(
            (to, name, restaurant_name, item_name, stock, threshold, menu_url)
        )
        return True, "ok"

    from app.services import email_service, push_service

    monkeypatch.setattr(push_service, "send_to_user", fake_push)
    monkeypatch.setattr(email_service, "send_low_stock_email", fake_email)
    resp = await client.patch(
        f"/api/v1/restaurants/{restaurant.id}/menu/{item.id}",
        headers=_headers(token),
        json={"stock_quantity": 1},
    )
    assert resp.status_code == 200, resp.text
    assert len(email_calls) == 1
    to, name, restaurant_name, item_name, stock, threshold, menu_url = (
        email_calls[0]
    )
    assert to == "owner-inventario@test.com"
    assert name == "Owner Inventario"
    assert restaurant_name == "Resto Growth"
    assert item_name == "Taco de pastor"
    assert stock == 1
    assert threshold == 2
    assert f"/web/restaurants/{restaurant.id}" in menu_url
    await db_session.refresh(item)
    assert item.low_stock_alerted_at is not None


async def test_growth_metrics_cart_recovery_memberships_and_searches(
    client, db_session
):
    admin_token, admin_id = await _register(
        client, "Admin Growth", "admin-growth@test.com"
    )
    admin = await db_session.get(User, admin_id)
    admin.is_superuser = True
    restaurant = await _restaurant(db_session, admin_id)
    plan = MembershipPlan(
        id=uuid.uuid4(),
        name="Plan Growth",
        description="Plan",
        price=Decimal("99.00"),
        period_days=30,
        free_deliveries=4,
        max_per_day=1,
        max_delivery_fee=Decimal("25.00"),
        discount_percent=Decimal("5"),
        max_discount_per_period=Decimal("20.00"),
        min_order_amount=Decimal("0.00"),
        max_distance_km=Decimal("6.00"),
        is_active=True,
    )
    db_session.add(plan)
    await db_session.flush()
    membership = UserMembership(
        user_id=admin_id,
        plan_id=plan.id,
        status="active",
        starts_at=datetime.now(timezone.utc) - timedelta(days=1),
        ends_at=datetime.now(timezone.utc) + timedelta(days=29),
        deliveries_used=0,
        price_paid=plan.price,
        receipt_status="approved",
    )
    db_session.add(membership)
    await db_session.flush()
    now = datetime.now(timezone.utc)
    order = Order(
        id=uuid.uuid4(),
        user_id=admin_id,
        restaurant_id=restaurant.id,
        status="delivered",
        subtotal=Decimal("200.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("190.00"),
        delivery_address="Calle 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="paid",
        membership_id=membership.id,
        membership_discount=Decimal("35.00"),
        placed_at=now,
        delivered_at=now,
    )
    db_session.add(order)
    for event_type, data in (
        ("cart_reminder_sent", {"channel": "push"}),
        ("cart_reminder_sent", {"channel": "email"}),
        ("cart_recovered", {"reminded": True}),
        ("cart_recovered", {"reminded": False}),
    ):
        db_session.add(
            AnalyticsEvent(
                restaurant_id=restaurant.id,
                event_type=event_type,
                path="/web/cart",
                event_data=data,
            )
        )
    for query, results in (("sushi", 0), ("sushi", 0), ("pizza", 3)):
        db_session.add(
            AnalyticsEvent(
                event_type="search",
                path="/web/restaurants",
                event_data={"query": query, "results": results},
            )
        )
    await db_session.commit()

    # El borrado de un carrito convertido registra la recuperación.
    token_customer, customer_id = await _register(
        client, "Cliente Growth", "cliente-growth@test.com"
    )
    cart = AnonymousCart(
        token=str(uuid.uuid4()),
        payload=[{"name": "Taco", "quantity": 1}],
        restaurant_id=restaurant.id,
        user_id=customer_id,
        reminder_sent_at=now,
        reminder_channel="push",
    )
    db_session.add(cart)
    await db_session.commit()
    deleted = await cart_service.delete_anonymous_cart(db_session, cart.token)
    await db_session.commit()
    assert deleted is True
    recovered = await db_session.scalar(
        select(AnalyticsEvent).where(
            AnalyticsEvent.event_type == "cart_recovered",
            AnalyticsEvent.event_data["reminded"].astext == "true",
        ).limit(1)
    )
    assert recovered is not None

    resp = await client.get(
        "/api/v1/analytics/summary",
        headers=_headers(admin_token),
        params={
            "date_from": (date.today() - timedelta(days=1)).isoformat(),
            "date_to": (date.today() + timedelta(days=1)).isoformat(),
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    growth = data["growth"]
    assert growth["cart_reminders_sent"] == 2
    assert growth["cart_recoveries"] == 3
    assert growth["reminded_recoveries"] == 2
    assert growth["cart_recovery_rate"] == 100.0
    assert growth["membership_orders"] == 1
    assert growth["membership_savings"] == "35.00"
    assert growth["active_memberships"] >= 1
    assert growth["searches_total"] == 3
    assert growth["searches_no_results"] == 2
    assert growth["top_zero_searches"][0] == {"query": "sushi", "count": 2}
    funnel = data["funnel"]
    assert "step_percent" in funnel[0]
    assert "step_percent" in funnel[1]
