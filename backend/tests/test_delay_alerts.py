"""Alertas automáticas de demora con ETA dinámico."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.restaurant import Restaurant
from app.services import delay_alert_service
from app.services.setting_service import set_setting


async def _register(client, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    return token, uuid.UUID(decode_access_token(token)["sub"])


async def _setup(client, db_session):
    _owner_token, owner_id = await _register(
        client, "Dueño Demora", "owner-demora@test.com"
    )
    _customer_token, customer_id = await _register(
        client, "Cliente Demora", "cliente-demora@test.com"
    )
    _courier_token, courier_user_id = await _register(
        client, "Repartidor Demora", "courier-demora@test.com"
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Resto Demora",
        owner_id=owner_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    dp = DeliveryPerson(
        id=uuid.uuid4(),
        user_id=courier_user_id,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
        current_location="SRID=4326;POINT(-100.995 20.645)",
    )
    db_session.add_all([restaurant, dp])
    await db_session.commit()
    return {
        "owner_id": owner_id,
        "customer_id": customer_id,
        "courier_user_id": courier_user_id,
        "restaurant": restaurant,
        "dp": dp,
    }


def _order(data, *, minutes_ago=60, estimated=30, **extra):
    placed = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    values = {
        "id": uuid.uuid4(),
        "user_id": data["customer_id"],
        "restaurant_id": data["restaurant"].id,
        "status": "preparing",
        "delivery_mode": "platform",
        "fulfillment_type": "delivery",
        "subtotal": Decimal("100.00"),
        "delivery_fee": Decimal("25.00"),
        "total": Decimal("125.00"),
        "delivery_address": "Calle Cliente 1",
        "delivery_location": "SRID=4326;POINT(-100.99 20.64)",
        "payment_method": "cash",
        "payment_status": "pending",
        "placed_at": placed,
        "estimated_delivery_min": estimated,
    }
    values.update(extra)
    return Order(**values)


async def test_delay_alert_notifies_customer_and_business_once(
    client, db_session, monkeypatch
):
    data = await _setup(client, db_session)
    order = _order(data)
    db_session.add(order)
    await db_session.commit()

    sent = []

    async def fake_send(db, user_id, title, body, data=None, style=None):
        sent.append({
            "user_id": user_id,
            "title": title,
            "body": body,
            "data": data or {},
            "style": style,
        })
        return {"sent": 1}

    monkeypatch.setattr(delay_alert_service, "send_to_user", fake_send)
    now = datetime.now(timezone.utc)
    count = await delay_alert_service.send_delay_alerts(db_session, now=now)
    assert count == 1
    assert {row["user_id"] for row in sent} == {
        data["customer_id"],
        data["owner_id"],
    }
    customer = next(
        row for row in sent if row["user_id"] == data["customer_id"]
    )
    assert customer["title"] == "Tu pedido se retrasa"
    assert "Nueva hora estimada: ~" in customer["body"]
    assert customer["data"]["type"] == "order_delay"
    business = next(row for row in sent if row["user_id"] == data["owner_id"])
    assert business["title"] == "Pedido retrasado"
    assert business["data"]["type"] == "order_delay_business"
    assert business["data"]["url"].endswith(
        f"/web/restaurants/{data['restaurant'].id}/orders"
    )

    await db_session.refresh(order)
    assert order.delay_alert_at is not None

    sent.clear()
    again = await delay_alert_service.send_delay_alerts(db_session, now=now)
    assert again == 0
    assert sent == []


async def test_delay_alert_skips_orders_not_due_or_closed(
    client, db_session, monkeypatch
):
    data = await _setup(client, db_session)
    not_due = _order(data, minutes_ago=10, estimated=30)
    delivered = _order(
        data, status="delivered", delivered_at=datetime.now(timezone.utc)
    )
    pickup = _order(data, delivery_mode="pickup", fulfillment_type="pickup")
    db_session.add_all([not_due, delivered, pickup])
    await db_session.commit()

    sent = []

    async def fake_send(db, user_id, title, body, data=None, style=None):
        sent.append(user_id)
        return {"sent": 1}

    monkeypatch.setattr(delay_alert_service, "send_to_user", fake_send)
    count = await delay_alert_service.send_delay_alerts(
        db_session, now=datetime.now(timezone.utc)
    )
    assert count == 0
    assert sent == []


async def test_delay_alert_includes_courier_and_respects_disable(
    client, db_session, monkeypatch
):
    data = await _setup(client, db_session)
    order = _order(
        data,
        status="picked_up",
        delivery_person_id=data["dp"].id,
    )
    db_session.add(order)
    await db_session.commit()

    sent = []

    async def fake_send(db, user_id, title, body, data=None, style=None):
        sent.append({"user_id": user_id, "title": title, "data": data or {}})
        return {"sent": 1}

    monkeypatch.setattr(delay_alert_service, "send_to_user", fake_send)
    count = await delay_alert_service.send_delay_alerts(
        db_session, now=datetime.now(timezone.utc)
    )
    assert count == 1
    assert any(row["data"].get("type") == "order_delay_courier" for row in sent)
    courier = next(
        row for row in sent
        if row["data"].get("type") == "order_delay_courier"
    )
    assert courier["user_id"] == data["courier_user_id"]
    assert courier["title"] == "Pedido retrasado"

    await set_setting(db_session, "DELAY_ALERT_ENABLED", "false")
    await db_session.commit()
    other = _order(data)
    db_session.add(other)
    await db_session.commit()
    sent.clear()
    disabled = await delay_alert_service.send_delay_alerts(
        db_session, now=datetime.now(timezone.utc)
    )
    assert disabled == 0
    assert sent == []


async def test_delay_alert_groups_multibusiness_children(
    client, db_session, monkeypatch
):
    data = await _setup(client, db_session)
    group = OrderGroup(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        status="preparing",
        delivery_address="Calle Cliente 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        total=Decimal("200.00"),
        payment_method="cash",
        payment_status="pending",
    )
    db_session.add(group)
    await db_session.flush()
    first = _order(data, parent_order_id=group.id)
    second = _order(data, parent_order_id=group.id)
    db_session.add_all([first, second])
    await db_session.commit()

    sent = []

    async def fake_send(db, user_id, title, body, data=None, style=None):
        sent.append({"user_id": user_id, "data": data or {}})
        return {"sent": 1}

    monkeypatch.setattr(delay_alert_service, "send_to_user", fake_send)
    count = await delay_alert_service.send_delay_alerts(
        db_session, now=datetime.now(timezone.utc)
    )
    assert count == 1
    customer_alerts = [
        row for row in sent
        if row["data"].get("type") == "order_delay"
    ]
    assert len(customer_alerts) == 1
    business_alerts = [
        row for row in sent
        if row["data"].get("type") == "order_delay_business"
    ]
    assert len(business_alerts) == 1
    await db_session.refresh(first)
    await db_session.refresh(second)
    assert first.delay_alert_at is not None
    assert second.delay_alert_at is not None
