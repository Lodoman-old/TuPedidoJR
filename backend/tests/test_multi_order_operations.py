"""Operación Fase 3: cancelaciones por subpedido y reparto agrupado."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _setup(client, db_session):
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner Ops",
            "email": "owner-ops@test.com",
            "password": "pass1234",
        },
    )
    owner_id = decode_access_token(owner.json()["access_token"])["sub"]
    customer = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cliente Ops",
            "email": "cliente-ops@test.com",
            "password": "pass1234",
        },
    )
    token = customer.json()["access_token"]
    restaurants = []
    from app.models.menu_item import MenuItem

    for name, price in (("Ops A", 100), ("Ops B", 50)):
        restaurant = Restaurant(
            id=uuid.uuid4(),
            name=name,
            owner_id=owner_id,
            location="SRID=4326;POINT(-99.13 19.43)",
            address="Calle 1",
            is_open=True,
            status="active",
            delivery_mode="platform",
            delivery_enabled=True,
            delivery_radius_m=5000,
            affiliation_expires_at=date.today() + timedelta(days=365),
        )
        db_session.add(restaurant)
        await db_session.flush()
        item = MenuItem(
            id=uuid.uuid4(),
            restaurant_id=restaurant.id,
            name=f"Producto {name}",
            price=Decimal(str(price)),
            preparation_time_min=5,
            is_available=True,
        )
        db_session.add(item)
        restaurants.append((restaurant, item))
    await db_session.commit()
    await set_setting(db_session, "MULTI_BUSINESS_ORDERS_ENABLED", "true")
    return token, restaurants


async def _create_group(client, token, restaurants):
    body = {
        "businesses": [
            {
                "restaurant_id": str(restaurants[0][0].id),
                "items": [{"menu_item_id": str(restaurants[0][1].id), "quantity": 2}],
            },
            {
                "restaurant_id": str(restaurants[1][0].id),
                "items": [{"menu_item_id": str(restaurants[1][1].id), "quantity": 1}],
            },
        ],
        "delivery_address": "Calle Principal 123",
        "delivery_location": {"lat": 19.44, "lng": -99.14},
        "payment_method": "cash",
    }
    resp = await client.post("/api/v1/multi-orders", json=body, headers=_headers(token))
    assert resp.status_code == 201, resp.text
    group_id = uuid.UUID(resp.json()["id"])
    return group_id, resp.json()


async def _children(db_session, group_id):
    return list(
        (
            await db_session.execute(
                select(Order)
                .where(Order.parent_order_id == group_id)
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )


async def test_cancel_secondary_rebalances_delivery_total(client, db_session):
    token, restaurants = await _setup(client, db_session)
    group_id, _ = await _create_group(client, token, restaurants)
    children = await _children(db_session, group_id)
    assert len(children) == 2
    group = await db_session.get(OrderGroup, group_id)
    assert Decimal(group.total) == Decimal("290.00")

    cancelled = await client.post(
        f"/api/v1/orders/{children[1].id}/cancel",
        json={"reason": "Sin producto"},
        headers=_headers(token),
    )
    assert cancelled.status_code == 200, cancelled.text
    await db_session.refresh(group)
    await db_session.refresh(children[0])
    await db_session.refresh(children[1])
    assert children[1].status == "cancelled"
    assert children[1].refund_status == "not_required"
    assert Decimal(group.delivery_total) == Decimal("25.00")
    assert Decimal(group.total) == Decimal("230.00")
    assert Decimal(children[0].delivery_fee) == Decimal("25.00")
    assert Decimal(children[0].flat_usage_fee) == Decimal("5.00")
    assert group.status == "pending"


async def test_cancel_primary_reassigns_base_fee_and_service_fee(client, db_session):
    token, restaurants = await _setup(client, db_session)
    group_id, _ = await _create_group(client, token, restaurants)
    children = await _children(db_session, group_id)
    primary, secondary = children[0], children[1]
    assert Decimal(primary.flat_usage_fee) == Decimal("5.00")
    assert Decimal(secondary.delivery_fee) == Decimal("10.00")

    cancelled = await client.post(
        f"/api/v1/orders/{primary.id}/cancel",
        json={},
        headers=_headers(token),
    )
    assert cancelled.status_code == 200, cancelled.text
    group = await db_session.get(OrderGroup, group_id)
    await db_session.refresh(secondary)
    await db_session.refresh(primary)
    assert primary.status == "cancelled"
    assert Decimal(primary.flat_usage_fee) == Decimal("0.00")
    assert Decimal(secondary.delivery_fee) == Decimal("25.00")
    assert Decimal(secondary.flat_usage_fee) == Decimal("5.00")
    assert Decimal(secondary.total) == Decimal("80.00")
    assert Decimal(group.delivery_total) == Decimal("25.00")
    assert Decimal(group.total) == Decimal("80.00")
    assert group.status == "pending"


async def test_cancel_all_suborders_cancels_parent(client, db_session):
    token, restaurants = await _setup(client, db_session)
    group_id, _ = await _create_group(client, token, restaurants)
    children = await _children(db_session, group_id)
    for child in children:
        resp = await client.post(
            f"/api/v1/orders/{child.id}/cancel",
            json={"reason": "Cancelado"},
            headers=_headers(token),
        )
        assert resp.status_code == 200, resp.text
    group = await db_session.get(OrderGroup, group_id)
    await db_session.refresh(group)
    assert group.status == "cancelled"
    assert group.refund_status == "not_required"
    await db_session.refresh(children[0])
    await db_session.refresh(children[1])
    assert children[0].status == "cancelled"
    assert children[1].status == "cancelled"


async def test_admin_monitor_groups_multi_business_and_assigns_as_one_service(
    client, db_session
):
    token, restaurants = await _setup(client, db_session)
    group_id, _ = await _create_group(client, token, restaurants)
    children = await _children(db_session, group_id)
    for child in children:
        child.status = "ready"
        child.confirmed_at = datetime.now(timezone.utc)
        child.ready_at = datetime.now(timezone.utc)
    await db_session.commit()

    admin = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Admin Ops Multi",
            "email": "admin-ops-multi@test.com",
            "password": "pass1234",
        },
    )
    admin_token = admin.json()["access_token"]
    admin_user = await db_session.get(
        User, uuid.UUID(decode_access_token(admin_token)["sub"])
    )
    admin_user.is_superuser = True

    courier = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Repartidor Monitor Multi",
            "email": "courier-monitor-multi@test.com",
            "password": "pass1234",
        },
    )
    courier_token = courier.json()["access_token"]
    dp = DeliveryPerson(
        user_id=uuid.UUID(decode_access_token(courier_token)["sub"]),
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
        current_location="SRID=4326;POINT(-99.13 19.43)",
    )
    db_session.add(dp)
    await db_session.commit()
    await db_session.refresh(dp)

    monitor = await client.get(
        "/api/v1/admin/delivery/monitor", headers=_headers(admin_token)
    )
    assert monitor.status_code == 200, monitor.text
    data = monitor.json()
    assert data["waiting_orders"] == []
    assert len(data["waiting_groups"]) == 1
    waiting_group = data["waiting_groups"][0]
    assert waiting_group["group_id"] == str(group_id)
    assert waiting_group["order_count"] == 2
    assert len(waiting_group["businesses"]) == 2
    assert waiting_group["status"] == "ready"

    assigned = await client.post(
        "/api/v1/admin/orders/assign-group",
        headers=_headers(admin_token),
        json={
            "courier_id": str(dp.id),
            "order_ids": [str(child.id) for child in children],
        },
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["count"] == 2

    monitor_after = await client.get(
        "/api/v1/admin/delivery/monitor", headers=_headers(admin_token)
    )
    data_after = monitor_after.json()
    assert data_after["waiting_groups"] == []
    courier_row = next(
        row for row in data_after["couriers"]["rows"]
        if row["id"] == str(dp.id)
    )
    # Un pedido multinegocio cuenta como un solo servicio activo.
    assert courier_row["active_services"] == 1


async def test_courier_available_accept_pickup_and_deliver_group(client, db_session):
    token, restaurants = await _setup(client, db_session)
    group_id, _ = await _create_group(client, token, restaurants)
    children = await _children(db_session, group_id)

    courier = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Repartidor Ops",
            "email": "courier-ops@test.com",
            "password": "pass1234",
        },
    )
    courier_token = courier.json()["access_token"]
    courier_id = decode_access_token(courier_token)["sub"]
    dp = DeliveryPerson(
        user_id=courier_id,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
        current_location="SRID=4326;POINT(-99.13 19.43)",
    )
    db_session.add(dp)
    await db_session.commit()
    await db_session.refresh(dp)

    for child in children:
        child.status = "ready"
        child.confirmed_at = datetime.now(timezone.utc)
        child.ready_at = datetime.now(timezone.utc)
    await db_session.commit()

    available_orders = await client.get(
        "/api/v1/delivery/available-orders",
        headers=_headers(courier_token),
    )
    assert available_orders.status_code == 200
    assert all(row["id"] not in {str(c.id) for c in children} for row in available_orders.json())

    available_groups = await client.get(
        "/api/v1/delivery/available-groups",
        params={"lat": 19.44, "lng": -99.14},
        headers=_headers(courier_token),
    )
    assert available_groups.status_code == 200, available_groups.text
    rows = available_groups.json()
    assert len(rows) == 1
    assert rows[0]["group_id"] == str(group_id)
    assert len(rows[0]["businesses"]) == 2
    assert rows[0]["delivery_earnings_total"] == "35.00"

    accepted = await client.post(
        f"/api/v1/delivery/accept-group/{group_id}",
        headers=_headers(courier_token),
    )
    assert accepted.status_code == 200, accepted.text
    await db_session.refresh(dp)
    assert dp.current_order_id == children[0].id
    for child in children:
        await db_session.refresh(child)
        assert child.delivery_person_id == dp.id

    for child in children:
        picked = await client.post(
            f"/api/v1/delivery/pickup/{child.id}",
            headers=_headers(courier_token),
        )
        assert picked.status_code == 200, picked.text
        await db_session.refresh(child)
        assert child.status == "picked_up"

    delivered = await client.post(
        f"/api/v1/delivery/deliver-group/{group_id}",
        headers=_headers(courier_token),
    )
    assert delivered.status_code == 200, delivered.text
    for child in children:
        await db_session.refresh(child)
        assert child.status == "delivered"
        assert child.delivered_at is not None
    group = await db_session.get(OrderGroup, group_id)
    await db_session.refresh(group)
    assert group.status == "delivered"
    await db_session.refresh(dp)
    assert dp.total_deliveries == 1
    assert Decimal(dp.pending_platform_debt) == Decimal("255.00")

    admin = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Admin Reporte Multi",
            "email": "admin-reporte-multi@test.com",
            "password": "pass1234",
        },
    )
    admin_token = admin.json()["access_token"]
    admin_user = await db_session.get(
        User, uuid.UUID(decode_access_token(admin_token)["sub"])
    )
    admin_user.is_superuser = True
    await db_session.commit()
    range_from = (date.today() - timedelta(days=1)).isoformat()
    range_to = (date.today() + timedelta(days=1)).isoformat()
    report = await client.get(
        "/api/v1/reports/summary",
        headers=_headers(admin_token),
        params={"date_from": range_from, "date_to": range_to},
    )
    assert report.status_code == 200, report.text
    totals = report.json()["totals"]
    assert totals["orders_delivered"] == 2
    assert totals["flat_fees"] == "5.00"  # costo por servicio una sola vez
    assert totals["delivery_fees"] == "35.00"
    assert totals["delivery_earnings"] == "35.00"
    assert totals["commissions"] == "10.00"
    assert totals["platform_revenue"] == "15.00"
    assert totals["total_collected"] == "290.00"

    cuts = await client.get(
        "/api/v1/admin/delivery/cuts",
        headers=_headers(admin_token),
        params={"date_from": range_from, "date_to": range_to},
    )
    assert cuts.status_code == 200, cuts.text
    cut_totals = cuts.json()["totals"]
    assert cut_totals["orders"] == 2
    assert cut_totals["cash_collected"] == "290.00"
    assert cut_totals["earnings"] == "35.00"
    assert cut_totals["debt_generated"] == "255.00"
