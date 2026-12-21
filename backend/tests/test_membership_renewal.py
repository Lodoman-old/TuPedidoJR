"""Renovación anticipada, ahorro visible y avisos de membresía."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.membership_plan import MembershipPlan
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User
from app.models.user_membership import MembershipDeliveryUse, UserMembership
from app.services import membership_reminder_service, membership_service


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


async def _plan(db_session, name="Plan Renovación", price="99.00", **extra):
    plan = MembershipPlan(
        id=uuid.uuid4(),
        name=name,
        description="Plan prueba",
        price=Decimal(price),
        period_days=30,
        free_deliveries=4,
        max_per_day=1,
        max_delivery_fee=Decimal("25.00"),
        discount_percent=Decimal("5"),
        max_discount_per_period=Decimal("20.00"),
        min_order_amount=Decimal("0.00"),
        max_distance_km=Decimal("6.00"),
        is_active=True,
        **extra,
    )
    db_session.add(plan)
    await db_session.commit()
    await db_session.refresh(plan)
    return plan


async def _membership(db_session, user_id, plan, days_left=2):
    now = datetime.now(timezone.utc)
    membership = UserMembership(
        user_id=user_id,
        plan_id=plan.id,
        status="active",
        starts_at=now - timedelta(days=28),
        ends_at=now + timedelta(days=days_left),
        deliveries_used=0,
        price_paid=plan.price,
        receipt_status="approved",
    )
    membership.plan = plan
    db_session.add(membership)
    await db_session.commit()
    await db_session.refresh(membership)
    return membership


async def _restaurant(db_session, owner_id):
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Resto Renovación",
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
    await db_session.commit()
    return restaurant


async def test_summary_shows_savings_breakdown_and_renewal_window(
    client, db_session
):
    token, user_id = await _register(
        client, "Cliente Ahorro", "cliente-ahorro@test.com"
    )
    plan = await _plan(db_session)
    membership = await _membership(db_session, user_id, plan, days_left=2)
    restaurant = await _restaurant(db_session, user_id)

    # Pedido entregado: $37 de ahorro, $25 de envío cubierto + $12 de 5%.
    order1 = Order(
        id=uuid.uuid4(),
        user_id=user_id,
        restaurant_id=restaurant.id,
        status="delivered",
        subtotal=Decimal("240.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("228.00"),
        delivery_address="Calle 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="paid",
        membership_id=membership.id,
        membership_discount=Decimal("37.00"),
        placed_at=datetime.now(timezone.utc),
        delivered_at=datetime.now(timezone.utc),
    )
    order2 = Order(
        id=uuid.uuid4(),
        user_id=user_id,
        restaurant_id=restaurant.id,
        status="delivered",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("120.00"),
        delivery_address="Calle 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="paid",
        membership_id=membership.id,
        membership_discount=Decimal("10.00"),
        placed_at=datetime.now(timezone.utc),
        delivered_at=datetime.now(timezone.utc),
    )
    pending_order = Order(
        id=uuid.uuid4(),
        user_id=user_id,
        restaurant_id=restaurant.id,
        status="pending",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("120.00"),
        delivery_address="Calle 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="pending",
        membership_id=membership.id,
        membership_discount=Decimal("25.00"),
    )
    db_session.add_all([order1, order2, pending_order])
    await db_session.flush()
    db_session.add_all([
        MembershipDeliveryUse(
            membership_id=membership.id,
            order_id=order1.id,
            amount=Decimal("25.00"),
            used_on=date.today(),
        ),
        MembershipDeliveryUse(
            membership_id=membership.id,
            order_id=order2.id,
            amount=Decimal("5.00"),
            used_on=date.today(),
        ),
    ])
    await db_session.commit()

    resp = await client.get(
        "/api/v1/memberships/me", headers=_headers(token)
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["has_active"] is True
    assert data["savings_total"] == "47.00"
    assert data["savings_deliveries"] == "30.00"
    assert data["savings_discount"] == "17.00"
    assert data["can_renew_early"] is True
    assert data["renewal_window_days"] == 3
    assert data["days_remaining"] == 2
    assert data["plan_price"] == "99.00"
    assert data["renewal"] is None


async def test_early_renewal_starts_when_current_ends(
    client, db_session, monkeypatch
):
    token, user_id = await _register(
        client, "Cliente Renueva", "cliente-renueva@test.com"
    )
    plan = await _plan(db_session)
    current = await _membership(db_session, user_id, plan, days_left=2)

    async def fake_validate(*args, **kwargs):
        return SimpleNamespace(status="high")

    monkeypatch.setattr(membership_service, "create_and_validate", fake_validate)
    resp = await client.post(
        "/api/v1/memberships/purchase",
        headers=_headers(token),
        json={"plan_id": str(plan.id), "proof_url": "https://example.com/pago.pdf"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "active"
    renewal = await db_session.get(
        UserMembership, uuid.UUID(data["membership_id"])
    )
    await db_session.refresh(current)
    assert renewal.renewal_of_id == current.id
    assert renewal.starts_at == current.ends_at
    assert renewal.ends_at == current.ends_at + timedelta(days=30)

    summary_resp = await client.get(
        "/api/v1/memberships/me", headers=_headers(token)
    )
    summary = summary_resp.json()
    assert summary["renewal"]["id"] == data["membership_id"]
    assert summary["renewal"]["status"] == "active"
    assert summary["can_renew_early"] is False

    again = await client.post(
        "/api/v1/memberships/purchase",
        headers=_headers(token),
        json={"plan_id": str(plan.id), "proof_url": "https://example.com/pago2.pdf"},
    )
    assert again.status_code == 409


async def test_early_renewal_requires_window_and_same_plan(
    client, db_session, monkeypatch
):
    token, user_id = await _register(
        client, "Cliente Ventana", "cliente-ventana@test.com"
    )
    plan = await _plan(db_session, name="Plan Ventana")
    other_plan = await _plan(db_session, name="Plan Otro", price="149.00")
    current = await _membership(db_session, user_id, plan, days_left=5)

    async def fake_validate(*args, **kwargs):
        return SimpleNamespace(status="high")

    monkeypatch.setattr(membership_service, "create_and_validate", fake_validate)
    too_early = await client.post(
        "/api/v1/memberships/purchase",
        headers=_headers(token),
        json={"plan_id": str(plan.id), "proof_url": "https://example.com/pago.pdf"},
    )
    assert too_early.status_code == 409
    assert "aún no está por vencer" in too_early.json()["detail"]

    current.ends_at = datetime.now(timezone.utc) + timedelta(days=2)
    await db_session.commit()
    different_plan = await client.post(
        "/api/v1/memberships/purchase",
        headers=_headers(token),
        json={
            "plan_id": str(other_plan.id),
            "proof_url": "https://example.com/pago.pdf",
        },
    )
    assert different_plan.status_code == 409
    assert "Solo puedes renovar tu plan actual" in different_plan.json()["detail"]


async def test_renewal_in_review_then_activated(
    client, db_session, monkeypatch
):
    token, user_id = await _register(
        client, "Cliente Revisión", "cliente-revision@test.com"
    )
    plan = await _plan(db_session)
    current = await _membership(db_session, user_id, plan, days_left=2)

    async def fake_validate(*args, **kwargs):
        return SimpleNamespace(status="review")

    monkeypatch.setattr(membership_service, "create_and_validate", fake_validate)
    resp = await client.post(
        "/api/v1/memberships/purchase",
        headers=_headers(token),
        json={"plan_id": str(plan.id), "proof_url": "https://example.com/pago.pdf"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "pending_review"
    renewal = await db_session.get(
        UserMembership, uuid.UUID(data["membership_id"])
    )
    assert renewal.renewal_of_id == current.id
    summary = (
        await client.get("/api/v1/memberships/me", headers=_headers(token))
    ).json()
    assert summary["renewal"]["status"] == "pending_review"
    assert summary["can_renew_early"] is False

    await membership_service.sync_receipt(
        db_session, SimpleNamespace(entity_id=renewal.id), True
    )
    await db_session.refresh(renewal)
    await db_session.refresh(current)
    assert renewal.status == "active"
    assert renewal.starts_at == current.ends_at
    assert renewal.ends_at == current.ends_at + timedelta(days=30)


async def test_membership_renewal_reminder_sends_once_and_skips_early(
    client, db_session, monkeypatch
):
    token, user_id = await _register(
        client, "Cliente Aviso", "cliente-aviso@test.com"
    )
    plan = await _plan(db_session)
    due = await _membership(db_session, user_id, plan, days_left=2)
    not_due_user_resp = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cliente Lejano",
            "email": "cliente-lejano@test.com",
            "password": "pass1234",
        },
    )
    not_due_token = not_due_user_resp.json()["access_token"]
    not_due_user_id = uuid.UUID(decode_access_token(not_due_token)["sub"])
    not_due = await _membership(db_session, not_due_user_id, plan, days_left=5)
    push_calls = []
    email_calls = []

    async def fake_push(db, user_id_arg, title, body, data=None, style=None):
        push_calls.append((str(user_id_arg), title, body, data))
        return {"sent": 1, "failed": 0, "deactivated": 0}

    async def fake_email(
        db, to, name, plan_name, ends_label, summary_lines, link
    ):
        email_calls.append((to, plan_name, ends_label, summary_lines, link))
        return True, "ok"

    monkeypatch.setattr(
        membership_reminder_service, "send_to_user", fake_push
    )
    monkeypatch.setattr(
        membership_reminder_service, "send_membership_renewal_email", fake_email
    )
    now = datetime.now(timezone.utc)
    stats = await membership_reminder_service.send_membership_renewal_reminders(
        db_session, now
    )
    assert stats["sent"] == 1
    assert stats["push"] == 1
    assert stats["email"] == 1
    assert len(push_calls) == 1
    assert len(email_calls) == 1
    pushed_user, title, body, data = push_calls[0]
    assert pushed_user == str(user_id)
    assert title == "Tu membresía está por vencer"
    assert data["url"] == "/web/memberships"
    assert data["type"] == "membership_renewal"
    to, plan_name, _ends_label, summary_lines, link = email_calls[0]
    assert to == "cliente-aviso@test.com"
    assert plan_name == "Plan Renovación"
    assert summary_lines
    assert any("Ahorro acumulado" in line for line in summary_lines)
    assert link.endswith("/web/memberships")

    await db_session.refresh(due)
    await db_session.refresh(not_due)
    assert due.renewal_reminder_sent_at is not None
    assert not_due.renewal_reminder_sent_at is None

    stats_again = await membership_reminder_service.send_membership_renewal_reminders(
        db_session, now + timedelta(minutes=1)
    )
    assert stats_again["sent"] == 0
    assert len(push_calls) == 1
    assert len(email_calls) == 1
