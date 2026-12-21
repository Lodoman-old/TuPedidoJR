"""Recargos temporales de reparto: 70/30 en pesos enteros."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.delivery_surcharge import DeliverySurcharge
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services.delivery_surcharge_service import split_surcharge
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["access_token"]


async def _setup(client, db_session, *, count=1):
    owner_token = await _register(client, "Owner Clima", "owner-clima@test.com")
    owner_id = decode_access_token(owner_token)["sub"]
    customer_token = await _register(
        client, "Cliente Clima", "cliente-clima@test.com"
    )
    admin_token = await _register(client, "Admin Clima", "admin-clima@test.com")
    admin = await db_session.get(
        User, uuid.UUID(decode_access_token(admin_token)["sub"])
    )
    admin.is_superuser = True
    restaurants = []
    for index in range(count):
        rid = uuid.uuid4()
        restaurant = Restaurant(
            id=rid,
            name=f"Resto Clima {index}",
            owner_id=owner_id,
            location="SRID=4326;POINT(-100.99 20.64)",
            address="Calle Clima 1",
            is_open=True,
            status="active",
            delivery_mode="platform",
            delivery_enabled=True,
            pickup_enabled=True,
            delivery_radius_m=20000,
            affiliation_expires_at=date.today() + timedelta(days=365),
        )
        item = MenuItem(
            id=uuid.uuid4(),
            restaurant_id=rid,
            name=f"Platillo Clima {index}",
            price=Decimal("100.00") if index == 0 else Decimal("50.00"),
            preparation_time_min=5,
            is_available=True,
        )
        db_session.add_all([restaurant, item])
        await db_session.flush()
        restaurants.append((restaurant, item))
    await db_session.commit()
    return customer_token, admin_token, restaurants


def _single_body(restaurant, item, **extra):
    body = {
        "restaurant_id": str(restaurant.id),
        "items": [{"menu_item_id": str(item.id), "quantity": 1}],
        "delivery_address": "Calle Clima 123",
        "delivery_location": {"lat": 20.64, "lng": -100.99},
        "payment_method": "cash",
    }
    body.update(extra)
    return body


def _multi_body(restaurants, **extra):
    body = {
        "businesses": [
            {
                "restaurant_id": str(restaurant.id),
                "items": [{"menu_item_id": str(item.id), "quantity": 1}],
            }
            for restaurant, item in restaurants
        ],
        "delivery_address": "Calle Clima 123",
        "delivery_location": {"lat": 20.64, "lng": -100.99},
        "payment_method": "cash",
    }
    body.update(extra)
    return body


def test_split_surcharge_rounds_to_whole_pesos_half_down():
    assert split_surcharge(10) == (
        Decimal("10"),
        Decimal("7"),
        Decimal("3"),
    )
    assert split_surcharge(15) == (
        Decimal("15"),
        Decimal("10"),
        Decimal("5"),
    )
    assert split_surcharge(20) == (
        Decimal("20"),
        Decimal("14"),
        Decimal("6"),
    )
    assert split_surcharge(25) == (
        Decimal("25"),
        Decimal("17"),
        Decimal("8"),
    )


async def test_admin_activate_deactivate_and_validation(client, db_session):
    _customer_token, admin_token, _restaurants = await _setup(client, db_session)
    denied = await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "rain",
            "label": "Lluvia",
            "amount": 15,
            "duration_minutes": 120,
        },
        headers=_headers(_customer_token),
    )
    assert denied.status_code == 403

    invalid = await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "rain",
            "label": "Lluvia",
            "amount": "10.50",
            "duration_minutes": 60,
        },
        headers=_headers(admin_token),
    )
    assert invalid.status_code == 400

    created = await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "rain",
            "label": "Lluvia",
            "amount": 15,
            "duration_minutes": 120,
            "notes": "Prueba",
        },
        headers=_headers(admin_token),
    )
    assert created.status_code == 200, created.text
    active = created.json()["active"]
    assert active["label"] == "Lluvia"
    assert active["amount"] == "15.00"
    assert active["courier_amount"] == "10.00"
    assert active["platform_amount"] == "5.00"
    assert active["status"] == "active"

    listed = await client.get(
        "/api/v1/admin/delivery-surcharges", headers=_headers(admin_token)
    )
    assert listed.status_code == 200
    assert listed.json()["active"]["id"] == active["id"]
    assert any(row["id"] == active["id"] for row in listed.json()["history"])

    config = await client.get("/api/v1/payments/config")
    assert config.status_code == 200
    assert config.json()["delivery_surcharge"]["amount"] == "15.00"

    # Activar otro desactiva el vigente anterior.
    second = await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "cold",
            "label": "Frío extremo",
            "amount": 10,
            "duration_minutes": 60,
        },
        headers=_headers(admin_token),
    )
    assert second.status_code == 200, second.text
    assert second.json()["active"]["label"] == "Frío extremo"
    old = await db_session.get(DeliverySurcharge, uuid.UUID(active["id"]))
    await db_session.refresh(old)
    assert old.active is False
    assert old.deactivated_at is not None

    off = await client.post(
        f"/api/v1/admin/delivery-surcharges/{second.json()['active']['id']}/deactivate",
        headers=_headers(admin_token),
    )
    assert off.status_code == 200, off.text
    listed_after = await client.get(
        "/api/v1/admin/delivery-surcharges", headers=_headers(admin_token)
    )
    assert listed_after.json()["active"] is None


async def test_single_order_estimate_create_courier_cash_and_reports(
    client, db_session
):
    token, admin_token, restaurants = await _setup(client, db_session)
    restaurant, item = restaurants[0]
    activated = await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "rain",
            "label": "Lluvia",
            "amount": 15,
            "duration_minutes": 120,
        },
        headers=_headers(admin_token),
    )
    assert activated.status_code == 200

    estimate = await client.post(
        "/api/v1/orders/estimate-price",
        json=_single_body(restaurant, item),
        headers=_headers(token),
    )
    assert estimate.status_code == 200, estimate.text
    assert estimate.json()["delivery_fee"] == "25.00"
    assert estimate.json()["surcharge_label"] == "Lluvia"
    assert estimate.json()["surcharge_total"] == "15.00"
    assert estimate.json()["surcharge_courier"] == "10.00"
    assert estimate.json()["surcharge_platform"] == "5.00"
    assert estimate.json()["total"] == "145.00"

    created = await client.post(
        "/api/v1/orders",
        json=_single_body(restaurant, item),
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["delivery_fee"] == "25.00"
    assert data["surcharge_label"] == "Lluvia"
    assert data["surcharge_total"] == "15.00"
    assert data["surcharge_courier"] == "10.00"
    assert data["surcharge_platform"] == "5.00"
    assert data["delivery_earnings"] == "35.00"
    assert data["total"] == "145.00"

    order = await db_session.get(Order, uuid.UUID(data["id"]))
    order.status = "ready"
    order.confirmed_at = datetime.now(timezone.utc)
    order.ready_at = datetime.now(timezone.utc)
    await db_session.commit()

    courier_token = await _register(client, "Repartidor Clima", "courier-clima@test.com")
    dp = DeliveryPerson(
        user_id=uuid.UUID(decode_access_token(courier_token)["sub"]),
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
        current_location="SRID=4326;POINT(-100.99 20.64)",
    )
    db_session.add(dp)
    await db_session.commit()
    await db_session.refresh(dp)

    available = await client.get(
        "/api/v1/delivery/available-orders",
        headers=_headers(courier_token),
    )
    assert available.status_code == 200
    row = next(r for r in available.json() if r["id"] == data["id"])
    assert row["surcharge_total"] == "15.00"
    assert row["surcharge_courier"] == "10.00"
    assert row["delivery_earnings"] == "35.00"

    accepted = await client.post(
        f"/api/v1/delivery/accept/{data['id']}", headers=_headers(courier_token)
    )
    assert accepted.status_code == 200, accepted.text
    picked = await client.post(
        f"/api/v1/delivery/pickup/{data['id']}", headers=_headers(courier_token)
    )
    assert picked.status_code == 200, picked.text
    delivered = await client.post(
        f"/api/v1/delivery/deliver/{data['id']}", headers=_headers(courier_token)
    )
    assert delivered.status_code == 200, delivered.text
    await db_session.refresh(dp)
    # total 145 - ganancia 35 = 110; incluye $5 de la parte plataforma del recargo.
    assert Decimal(dp.pending_platform_debt) == Decimal("110.00")

    report = await client.get(
        "/api/v1/reports/summary",
        params={
            "date_from": (date.today() - timedelta(days=1)).isoformat(),
            "date_to": (date.today() + timedelta(days=1)).isoformat(),
        },
        headers=_headers(admin_token),
    )
    assert report.status_code == 200, report.text
    totals = report.json()["totals"]
    assert totals["surcharges_total"] == "15.00"
    assert totals["surcharges_courier"] == "10.00"
    assert totals["surcharges_platform"] == "5.00"
    assert totals["platform_revenue"] == "15.00"  # comisión 5 + cuota 5 + recargo 5
    csv_resp = await client.get(
        "/api/v1/reports/orders.csv",
        params={
            "date_from": (date.today() - timedelta(days=1)).isoformat(),
            "date_to": (date.today() + timedelta(days=1)).isoformat(),
        },
        headers=_headers(admin_token),
    )
    assert csv_resp.status_code == 200
    header = csv_resp.text.splitlines()[0]
    assert "Recargo cliente" in header
    assert "Recargo plataforma" in header


async def test_membership_does_not_cover_surcharge_and_instances_do_not_apply(
    client, db_session
):
    from app.models.membership_plan import MembershipPlan
    from app.models.user_membership import UserMembership

    token, admin_token, restaurants = await _setup(client, db_session)
    restaurant, item = restaurants[0]
    customer = await db_session.scalar(
        select(User).where(User.email == "cliente-clima@test.com")
    )
    plan = MembershipPlan(
        id=uuid.uuid4(),
        name="Plan Clima",
        description="Plan prueba",
        price=Decimal("99.00"),
        period_days=30,
        free_deliveries=4,
        max_per_day=1,
        max_delivery_fee=Decimal("25.00"),
        discount_percent=Decimal("0"),
        max_discount_per_period=Decimal("20.00"),
        min_order_amount=Decimal("0.00"),
        max_distance_km=Decimal("6.00"),
        is_active=True,
    )
    db_session.add(plan)
    await db_session.flush()
    db_session.add(
        UserMembership(
            user_id=customer.id,
            plan_id=plan.id,
            status="active",
            starts_at=datetime.now(timezone.utc) - timedelta(days=1),
            ends_at=datetime.now(timezone.utc) + timedelta(days=29),
            deliveries_used=0,
            price_paid=plan.price,
            receipt_status="approved",
        )
    )
    await db_session.commit()
    await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "rain",
            "label": "Lluvia",
            "amount": 15,
            "duration_minutes": 120,
        },
        headers=_headers(admin_token),
    )
    estimate = await client.post(
        "/api/v1/orders/estimate-price",
        json=_single_body(restaurant, item),
        headers=_headers(token),
    )
    assert estimate.status_code == 200, estimate.text
    data = estimate.json()
    assert data["membership_discount"] == "25.00"
    assert data["surcharge_total"] == "15.00"
    assert data["total"] == "120.00"  # 145 - 25 de membresía; recargo intacto

    scheduled = await client.post(
        "/api/v1/orders/estimate-price",
        json=_single_body(
            restaurant,
            item,
            scheduled_for=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        ),
        headers=_headers(token),
    )
    assert scheduled.status_code == 200, scheduled.text
    assert scheduled.json()["surcharge_total"] == "0.00"
    assert scheduled.json()["total"] == "105.00"  # 130 - 25 de membresía, sin recargo

    pickup = await client.post(
        "/api/v1/orders/estimate-price",
        json=_single_body(restaurant, item, fulfillment_type="pickup"),
        headers=_headers(token),
    )
    assert pickup.status_code == 200, pickup.text
    assert pickup.json()["surcharge_total"] == "0.00"

    restaurant.delivery_mode = "own"
    restaurant.delivery_fee = Decimal("20.00")
    await db_session.commit()
    own = await client.post(
        "/api/v1/orders/estimate-price",
        json=_single_body(restaurant, item),
        headers=_headers(token),
    )
    assert own.status_code == 200, own.text
    assert own.json()["surcharge_total"] == "0.00"

    # Un recargo vencido deja de aplicarse automáticamente.
    restaurant.delivery_mode = "platform"
    await db_session.commit()
    active_rows = list(
        (
            await db_session.execute(
                select(DeliverySurcharge).where(DeliverySurcharge.active.is_(True))
            )
        ).scalars().all()
    )
    for row in active_rows:
        row.ends_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db_session.commit()
    expired = await client.post(
        "/api/v1/orders/estimate-price",
        json=_single_body(restaurant, item),
        headers=_headers(token),
    )
    assert expired.status_code == 200, expired.text
    assert expired.json()["surcharge_total"] == "0.00"


async def test_multi_order_surcharge_once_rebalance_and_cancel(client, db_session):
    token, admin_token, restaurants = await _setup(client, db_session, count=2)
    await set_setting(db_session, "MULTI_BUSINESS_ORDERS_ENABLED", "true")
    await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "rain",
            "label": "Lluvia",
            "amount": 15,
            "duration_minutes": 120,
        },
        headers=_headers(admin_token),
    )
    body = _multi_body(restaurants)
    preview = await client.post(
        "/api/v1/multi-orders/preview", json=body, headers=_headers(token)
    )
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    assert pdata["delivery_total"] == "35.00"
    assert pdata["surcharge_label"] == "Lluvia"
    assert pdata["surcharge_total"] == "15.00"
    assert pdata["surcharge_courier"] == "10.00"
    assert pdata["surcharge_platform"] == "5.00"
    assert pdata["total"] == "205.00"

    created = await client.post(
        "/api/v1/multi-orders", json=body, headers=_headers(token)
    )
    assert created.status_code == 201, created.text
    gdata = created.json()
    assert gdata["surcharge_total"] == "15.00"
    assert gdata["total"] == "205.00"
    group = await db_session.get(OrderGroup, uuid.UUID(gdata["id"]))
    await db_session.refresh(group)
    assert Decimal(group.surcharge_total) == Decimal("15.00")
    assert Decimal(group.surcharge_courier) == Decimal("10.00")
    assert Decimal(group.surcharge_platform) == Decimal("5.00")
    children = list(
        (
            await db_session.execute(
                select(Order)
                .where(Order.parent_order_id == group.id)
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )
    assert len(children) == 2
    primary, secondary = children[0], children[1]
    assert Decimal(primary.surcharge_total) == Decimal("15.00")
    assert Decimal(primary.delivery_earnings) == Decimal("35.00")
    assert Decimal(secondary.surcharge_total) == Decimal("0.00")
    assert Decimal(secondary.delivery_earnings) == Decimal("10.00")

    cancelled = await client.post(
        f"/api/v1/orders/{secondary.id}/cancel",
        json={"reason": "Sin producto"},
        headers=_headers(token),
    )
    assert cancelled.status_code == 200, cancelled.text
    await db_session.refresh(group)
    await db_session.refresh(primary)
    await db_session.refresh(secondary)
    assert Decimal(group.total) == Decimal("145.00")
    assert Decimal(group.surcharge_total) == Decimal("15.00")
    assert Decimal(primary.surcharge_total) == Decimal("15.00")
    assert Decimal(primary.delivery_earnings) == Decimal("35.00")
    assert Decimal(secondary.surcharge_total) == Decimal("0.00")

    # Segundo pedido para probar cancelación del primario y reasignación del recargo.
    created2 = await client.post(
        "/api/v1/multi-orders", json=body, headers=_headers(token)
    )
    assert created2.status_code == 201, created2.text
    group2 = await db_session.get(OrderGroup, uuid.UUID(created2.json()["id"]))
    children2 = list(
        (
            await db_session.execute(
                select(Order)
                .where(Order.parent_order_id == group2.id)
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )
    primary2, secondary2 = children2[0], children2[1]
    cancelled_primary = await client.post(
        f"/api/v1/orders/{primary2.id}/cancel",
        json={"reason": "Sin producto"},
        headers=_headers(token),
    )
    assert cancelled_primary.status_code == 200, cancelled_primary.text
    await db_session.refresh(group2)
    await db_session.refresh(primary2)
    await db_session.refresh(secondary2)
    assert secondary2.status == "pending"
    assert Decimal(secondary2.surcharge_total) == Decimal("15.00")
    assert Decimal(secondary2.surcharge_courier) == Decimal("10.00")
    assert Decimal(secondary2.delivery_fee) == Decimal("25.00")
    assert Decimal(secondary2.delivery_earnings) == Decimal("35.00")
    assert Decimal(secondary2.total) == Decimal("95.00")
    assert Decimal(group2.total) == Decimal("95.00")
    assert Decimal(group2.surcharge_total) == Decimal("15.00")

    last = await client.post(
        f"/api/v1/orders/{secondary2.id}/cancel",
        json={"reason": "Cancelar todo"},
        headers=_headers(token),
    )
    assert last.status_code == 200, last.text
    await db_session.refresh(group2)
    assert group2.status == "cancelled"


async def test_transfer_cancellation_refunds_surcharge(client, db_session):
    token, admin_token, restaurants = await _setup(client, db_session)
    await set_setting(db_session, "TRANSFER_ENABLED", "true")
    restaurant, item = restaurants[0]
    await client.post(
        "/api/v1/admin/delivery-surcharges",
        json={
            "reason": "rain",
            "label": "Lluvia",
            "amount": 15,
            "duration_minutes": 120,
        },
        headers=_headers(admin_token),
    )
    created = await client.post(
        "/api/v1/orders",
        json=_single_body(restaurant, item, payment_method="transfer"),
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    data = created.json()
    order = await db_session.get(Order, uuid.UUID(data["id"]))
    order.payment_status = "approved"
    await db_session.commit()
    cancelled = await client.post(
        f"/api/v1/orders/{data['id']}/cancel",
        json={"reason": "Prueba reembolso"},
        headers=_headers(token),
    )
    assert cancelled.status_code == 200, cancelled.text
    await db_session.refresh(order)
    assert Decimal(order.refund_amount) == Decimal("145.00")
    assert order.refund_status == "pending"
