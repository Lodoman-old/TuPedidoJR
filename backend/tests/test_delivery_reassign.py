"""Reasignación de pedidos activos entre repartidores."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.audit_log import AuditLog
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, db_session, name, email, *, superuser=False):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    user_id = uuid.UUID(decode_access_token(token)["sub"])
    if superuser:
        user = await db_session.get(User, user_id)
        user.is_superuser = True
        await db_session.commit()
    return token, user_id


async def _setup(client, db_session):
    admin_token, admin_id = await _register(
        client, db_session, "Admin Reasigna", "admin-reasigna@test.com", superuser=True
    )
    _courier_a_token, courier_a_user = await _register(
        client, db_session, "Repartidor A", "courier-a-reasigna@test.com"
    )
    _courier_b_token, courier_b_user = await _register(
        client, db_session, "Repartidor B", "courier-b-reasigna@test.com"
    )
    customer_token, customer_id = await _register(
        client, db_session, "Cliente Reasigna", "cliente-reasigna@test.com"
    )
    courier_a = DeliveryPerson(
        id=uuid.uuid4(),
        user_id=courier_a_user,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
    )
    courier_b = DeliveryPerson(
        id=uuid.uuid4(),
        user_id=courier_b_user,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Resto Reasigna",
        owner_id=admin_id,
        location="SRID=4326;POINT(-100.99 20.64)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode="platform",
        delivery_enabled=True,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add_all([courier_a, courier_b, restaurant])
    await db_session.commit()
    return {
        "admin_token": admin_token,
        "admin_id": admin_id,
        "customer_token": customer_token,
        "courier_a": courier_a,
        "courier_b": courier_b,
        "customer_id": customer_id,
        "restaurant": restaurant,
    }


def _order(data, *, status="ready"):
    return Order(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        restaurant_id=data["restaurant"].id,
        delivery_person_id=data["courier_a"].id,
        status=status,
        delivery_mode="platform",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("125.00"),
        delivery_earnings=Decimal("25.00"),
        delivery_address="Calle Cliente 1",
        delivery_location="SRID=4326;POINT(-100.99 20.64)",
        payment_method="cash",
        payment_status="pending",
    )


async def test_admin_reassigns_active_order(client, db_session, monkeypatch):
    from app.services import delivery_reassign_service

    data = await _setup(client, db_session)
    order = _order(data)
    db_session.add(order)
    await db_session.flush()
    data["courier_a"].current_order_id = order.id
    await db_session.commit()

    scheduled = []
    monkeypatch.setattr(
        delivery_reassign_service,
        "schedule_courier_reassigned",
        lambda order_id, old_id, new_id: scheduled.append((order_id, old_id, new_id)),
    )
    resp = await client.post(
        f"/api/v1/admin/orders/{order.id}/reassign-courier",
        json={"courier_id": str(data["courier_b"].id)},
        headers=_headers(data["admin_token"]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == str(order.id)

    await db_session.refresh(order)
    await db_session.refresh(data["courier_a"])
    await db_session.refresh(data["courier_b"])
    assert order.delivery_person_id == data["courier_b"].id
    assert data["courier_a"].current_order_id is None
    assert data["courier_b"].current_order_id == order.id
    assert scheduled == [
        (str(order.id), str(data["courier_a"].id), str(data["courier_b"].id))
    ]

    logs = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "order.reassign_courier")
        )
    ).scalars().all()
    assert len(logs) == 1
    assert logs[0].entity_id == str(order.id)
    assert logs[0].detail["old_courier_id"] == str(data["courier_a"].id)
    assert logs[0].detail["new_courier_id"] == str(data["courier_b"].id)
    assert logs[0].detail["new_courier_name"] == "Repartidor B"


async def test_reassign_rejects_same_unavailable_and_closed(client, db_session):
    data = await _setup(client, db_session)
    order = _order(data)
    db_session.add(order)
    await db_session.commit()

    same = await client.post(
        f"/api/v1/admin/orders/{order.id}/reassign-courier",
        json={"courier_id": str(data["courier_a"].id)},
        headers=_headers(data["admin_token"]),
    )
    assert same.status_code == 400

    data["courier_b"].is_available = False
    await db_session.commit()
    unavailable = await client.post(
        f"/api/v1/admin/orders/{order.id}/reassign-courier",
        json={"courier_id": str(data["courier_b"].id)},
        headers=_headers(data["admin_token"]),
    )
    assert unavailable.status_code == 400
    assert "disponible" in unavailable.json()["detail"].lower()

    data["courier_b"].is_available = True
    order.status = "delivered"
    await db_session.commit()
    closed = await client.post(
        f"/api/v1/admin/orders/{order.id}/reassign-courier",
        json={"courier_id": str(data["courier_b"].id)},
        headers=_headers(data["admin_token"]),
    )
    assert closed.status_code == 400
    assert "cerrado" in closed.json()["detail"].lower()


async def test_reassign_requires_admin_and_courier_with_capacity(client, db_session):
    data = await _setup(client, db_session)
    order = _order(data)
    db_session.add(order)
    await db_session.commit()

    forbidden = await client.post(
        f"/api/v1/admin/orders/{order.id}/reassign-courier",
        json={"courier_id": str(data["courier_b"].id)},
        headers=_headers(data["customer_token"]),
    )
    assert forbidden.status_code == 403

    await set_setting(db_session, "MAX_ACTIVE_SERVICES", "1")
    await db_session.commit()
    busy = _order(data)
    busy.delivery_person_id = data["courier_b"].id
    db_session.add(busy)
    await db_session.commit()

    limited = await client.post(
        f"/api/v1/admin/orders/{order.id}/reassign-courier",
        json={"courier_id": str(data["courier_b"].id)},
        headers=_headers(data["admin_token"]),
    )
    assert limited.status_code == 400
    assert "límite es 1" in limited.json()["detail"].lower()


async def test_reassign_group_moves_all_children(client, db_session, monkeypatch):
    from app.services import delivery_reassign_service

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
    children = []
    for _ in range(2):
        child = _order(data)
        child.parent_order_id = group.id
        db_session.add(child)
        children.append(child)
    await db_session.commit()

    scheduled = []
    monkeypatch.setattr(
        delivery_reassign_service,
        "schedule_courier_reassigned",
        lambda order_id, old_id, new_id: scheduled.append(order_id),
    )
    resp = await client.post(
        f"/api/v1/admin/orders/{children[0].id}/reassign-courier",
        json={"courier_id": str(data["courier_b"].id)},
        headers=_headers(data["admin_token"]),
    )
    assert resp.status_code == 200, resp.text
    for child in children:
        await db_session.refresh(child)
        assert child.delivery_person_id == data["courier_b"].id
    assert len(scheduled) == 1
    assert scheduled[0] in {str(child.id) for child in children}
