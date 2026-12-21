"""Pedidos multinegocio: preview, creación, pagos y reglas financieras."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import func, select

from app.core.security import decode_access_token
from app.models.membership_plan import MembershipPlan
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.receipt_validation import ReceiptValidation
from app.models.restaurant import Restaurant
from app.models.user import User
from app.models.user_membership import MembershipDeliveryUse, UserMembership
from app.services import multi_order_payment_service
from app.services.setting_service import set_setting


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _make_restaurant(db_session, owner_id, name, price, *, delivery_mode="platform"):
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name=name,
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        status="active",
        delivery_mode=delivery_mode,
        delivery_enabled=True,
        delivery_radius_m=5000,
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.flush()
    from app.models.menu_item import MenuItem

    item = MenuItem(
        id=uuid.uuid4(),
        restaurant_id=restaurant.id,
        name=f"Producto {name}",
        price=Decimal(str(price)),
        preparation_time_min=5,
        is_available=True,
    )
    db_session.add(item)
    await db_session.flush()
    return restaurant, item


async def _setup(client, db_session):
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner Multi",
            "email": "owner-multi@test.com",
            "password": "pass1234",
        },
    )
    owner_id = decode_access_token(owner.json()["access_token"])["sub"]
    customer = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cliente Multi",
            "email": "cliente-multi@test.com",
            "password": "pass1234",
        },
    )
    customer_token = customer.json()["access_token"]
    customer_id = decode_access_token(customer_token)["sub"]
    restaurants = []
    for name, price in (("Negocio A", 100), ("Negocio B", 50), ("Negocio C", 25)):
        restaurants.append(await _make_restaurant(db_session, owner_id, name, price))
    await db_session.commit()
    await set_setting(db_session, "MULTI_BUSINESS_ORDERS_ENABLED", "true")
    return customer_token, customer_id, restaurants


def _body(restaurants, quantities=(2, 1), **extra):
    businesses = []
    for (restaurant, item), quantity in zip(restaurants, quantities):
        businesses.append({
            "restaurant_id": str(restaurant.id),
            "items": [{"menu_item_id": str(item.id), "quantity": quantity}],
        })
    payload = {
        "businesses": businesses,
        "delivery_address": "Calle Principal 123",
        "delivery_location": {"lat": 19.44, "lng": -99.14},
        "payment_method": "cash",
    }
    payload.update(extra)
    return payload


async def test_preview_two_businesses_delivery_and_service_fee(client, db_session):
    token, _customer_id, restaurants = await _setup(client, db_session)
    preview = await client.post(
        "/api/v1/multi-orders/preview",
        json=_body(restaurants[:2]),
        headers=_headers(token),
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["subtotal"] == "250.00"
    assert data["delivery_total"] == "35.00"
    assert data["service_fee"] == "5.00"
    assert data["total"] == "290.00"
    assert len(data["businesses"]) == 2
    assert data["businesses"][0]["delivery_fee"] == "25.00"
    assert data["businesses"][1]["delivery_fee"] == "10.00"
    assert data["extra_fee"] == "10.00"
    assert data["max_businesses"] == 3


async def test_preview_three_businesses_and_limits(client, db_session):
    token, _customer_id, restaurants = await _setup(client, db_session)
    preview = await client.post(
        "/api/v1/multi-orders/preview",
        json=_body(restaurants, quantities=(1, 1, 1)),
        headers=_headers(token),
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["subtotal"] == "175.00"
    assert data["delivery_total"] == "45.00"
    assert data["total"] == "225.00"
    assert [b["delivery_fee"] for b in data["businesses"]] == [
        "25.00", "10.00", "10.00"
    ]

    single = await client.post(
        "/api/v1/multi-orders/preview",
        json=_body(restaurants[:1]),
        headers=_headers(token),
    )
    assert single.status_code == 400

    await set_setting(db_session, "MULTI_BUSINESS_MAX_BUSINESSES", "2")
    over_limit = await client.post(
        "/api/v1/multi-orders/preview",
        json=_body(restaurants, quantities=(1, 1, 1)),
        headers=_headers(token),
    )
    assert over_limit.status_code == 400


async def test_create_cash_multi_order_creates_parent_and_children(client, db_session):
    token, customer_id, restaurants = await _setup(client, db_session)
    created = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2]),
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["payment_method"] == "cash"
    assert data["payment_status"] == "pending"
    assert data["delivery_total"] == "35.00"
    assert data["service_fee"] == "5.00"
    assert data["total"] == "290.00"
    assert len(data["businesses"]) == 2

    group = await db_session.get(OrderGroup, uuid.UUID(data["id"]))
    assert group is not None
    assert group.user_id == uuid.UUID(customer_id)
    assert group.payment_method == "cash"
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
    assert {str(child.parent_order_id) for child in children} == {str(group.id)}
    assert sum(Decimal(child.delivery_fee) for child in children) == Decimal("35.00")
    assert sum(Decimal(child.platform_commission) for child in children) == Decimal("10.00")
    assert sum(Decimal(child.flat_usage_fee) for child in children) == Decimal("5.00")
    assert sum(Decimal(child.total) for child in children) == Decimal("290.00")

    detail = await client.get(
        f"/api/v1/multi-orders/{group.id}", headers=_headers(token)
    )
    assert detail.status_code == 200
    assert len(detail.json()["businesses"]) == 2

    listing = await client.get("/api/v1/multi-orders", headers=_headers(token))
    assert listing.status_code == 200
    assert any(row["id"] == str(group.id) for row in listing.json()["groups"])


async def test_transfer_multi_order_and_switch_to_cash(client, db_session):
    token, _customer_id, restaurants = await _setup(client, db_session)
    disabled = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2], payment_method="transfer"),
        headers=_headers(token),
    )
    assert disabled.status_code == 400

    await set_setting(db_session, "TRANSFER_ENABLED", "true")
    created = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2], payment_method="transfer"),
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    group_id = created.json()["id"]
    assert created.json()["payment_status"] == "pending"

    duplicate = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2], payment_method="transfer"),
        headers=_headers(token),
    )
    assert duplicate.status_code == 409

    switched = await client.post(
        f"/api/v1/multi-orders/{group_id}/switch-to-cash",
        headers=_headers(token),
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["payment_method"] == "cash"
    children = list(
        (
            await db_session.execute(
                select(Order).where(Order.parent_order_id == uuid.UUID(group_id))
            )
        ).scalars().all()
    )
    assert all(child.payment_method == "cash" for child in children)


async def test_multi_order_rejects_own_delivery_business(client, db_session):
    token, _customer_id, restaurants = await _setup(client, db_session)
    restaurants[1][0].delivery_mode = "own"
    await db_session.commit()
    resp = await client.post(
        "/api/v1/multi-orders/preview",
        json=_body(restaurants[:2]),
        headers=_headers(token),
    )
    assert resp.status_code == 400
    assert "reparto propio" in resp.json()["detail"]


async def test_multi_order_rolls_back_when_inventory_is_insufficient(
    client, db_session,
):
    token, _customer_id, restaurants = await _setup(client, db_session)
    restaurant, item = restaurants[0]
    restaurant.inventory_enabled = True
    item.stock_quantity = 1
    await db_session.commit()
    resp = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2], quantities=(2, 1)),
        headers=_headers(token),
    )
    assert resp.status_code == 409
    groups_count = await db_session.scalar(select(func.count(OrderGroup.id)))
    assert groups_count == 0
    await db_session.refresh(item)
    assert item.stock_quantity == 1


async def test_multi_order_membership_covers_base_delivery_and_5_percent(
    client, db_session,
):
    token, customer_id, restaurants = await _setup(client, db_session)
    plan = MembershipPlan(
        id=uuid.uuid4(),
        name="Plan Multi Test",
        description="Plan prueba",
        price=Decimal("149.00"),
        period_days=30,
        free_deliveries=6,
        max_per_day=1,
        max_delivery_fee=Decimal("25.00"),
        discount_percent=Decimal("5"),
        max_discount_per_period=Decimal("35.00"),
        min_order_amount=Decimal("150.00"),
        max_distance_km=Decimal("6.00"),
        is_active=True,
    )
    db_session.add(plan)
    await db_session.flush()
    membership = UserMembership(
        user_id=uuid.UUID(customer_id),
        plan_id=plan.id,
        status="active",
        starts_at=datetime.now(timezone.utc) - timedelta(days=1),
        ends_at=datetime.now(timezone.utc) + timedelta(days=29),
        deliveries_used=0,
        price_paid=plan.price,
        receipt_status="approved",
    )
    db_session.add(membership)
    await db_session.commit()

    body = _body(restaurants[:2])
    preview = await client.post(
        "/api/v1/multi-orders/preview",
        json=body,
        headers=_headers(token),
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["delivery_total"] == "35.00"
    assert data["membership_discount"] == "37.00"
    assert data["total"] == "253.00"

    created = await client.post(
        "/api/v1/multi-orders",
        json=body,
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    group = await db_session.get(OrderGroup, uuid.UUID(created.json()["id"]))
    assert Decimal(group.membership_discount) == Decimal("37.00")
    assert Decimal(group.total) == Decimal("253.00")
    await db_session.refresh(membership)
    assert membership.deliveries_used == 1
    use = await db_session.scalar(
        select(MembershipDeliveryUse).where(
            MembershipDeliveryUse.membership_id == membership.id
        )
    )
    assert use is not None
    assert Decimal(use.amount) == Decimal("25.00")


async def _fake_accounts(db):
    return [{
        "clabe": "012345678901234567",
        "bank_code": "012",
        "bank_name": "Banco Prueba",
        "holder": "TuPedidoJR",
    }]


async def test_multi_order_transfer_validated_with_cep_key(
    client, db_session, monkeypatch,
):
    token, _customer_id, restaurants = await _setup(client, db_session)
    await set_setting(db_session, "TRANSFER_ENABLED", "true")
    await set_setting(db_session, "CEP_ENABLED", "true")
    created = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2], payment_method="transfer"),
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    group_id = created.json()["id"]

    monkeypatch.setattr(
        multi_order_payment_service.bank_service,
        "receiver_accounts",
        _fake_accounts,
    )

    async def fake_validate_transfer(**kwargs):
        return {"ok": True, "clave": kwargs.get("clave_rastreo")}

    monkeypatch.setattr(
        multi_order_payment_service, "validate_transfer", fake_validate_transfer
    )
    resp = await client.post(
        f"/api/v1/multi-orders/{group_id}/validate-transfer",
        json={"clave_rastreo": "1234567890", "sender_bank": "01400"},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["payment_status"] == "approved"
    assert resp.json()["cep_status"] == "valid"
    group = await db_session.get(OrderGroup, uuid.UUID(group_id))
    await db_session.refresh(group)
    assert group.payment_status == "approved"
    assert group.cep_status == "valid"
    assert group.transfer_tracking_key == "1234567890"
    children = list(
        (
            await db_session.execute(
                select(Order).where(Order.parent_order_id == group.id)
            )
        ).scalars().all()
    )
    assert children and all(child.payment_status == "approved" for child in children)


async def test_multi_order_transfer_receipt_preapproved_and_admin_settle(
    client, db_session, monkeypatch,
):
    token, _customer_id, restaurants = await _setup(client, db_session)
    await set_setting(db_session, "TRANSFER_ENABLED", "true")
    await set_setting(db_session, "CEP_ENABLED", "true")
    await set_setting(db_session, "RECEIPT_VALIDATION_PROVIDER", "apicep")
    await set_setting(db_session, "RECEIPT_VALIDATION_ENABLED", "true")
    await set_setting(db_session, "APICEP_API_KEY", "test-key")
    created = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2], payment_method="transfer"),
        headers=_headers(token),
    )
    assert created.status_code == 201, created.text
    group_id = created.json()["id"]

    monkeypatch.setattr(
        multi_order_payment_service.bank_service,
        "receiver_accounts",
        _fake_accounts,
    )

    async def fake_save_document(file):
        return "/tmp/multi-receipt.pdf"

    async def fake_validate_receipt(*args, **kwargs):
        assert args[1] == "multi_order_transfer"
        return SimpleNamespace(
            status="high",
            extracted={
                "trackingKey": "9988776655",
                "senderBank": "014",
            },
            issues=[],
            summary=None,
            error=None,
        )

    monkeypatch.setattr(
        multi_order_payment_service, "save_document", fake_save_document
    )
    monkeypatch.setattr(
        multi_order_payment_service,
        "create_and_validate",
        fake_validate_receipt,
    )
    resp = await client.post(
        f"/api/v1/multi-orders/{group_id}/validate-transfer-receipt",
        files={"file": ("receipt.pdf", b"%PDF-1.4", "application/pdf")},
        headers=_headers(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["payment_status"] == "approved"

    # Rechazo/confirmación manual de un comprobante en revisión.
    await set_setting(db_session, "TRANSFER_ENABLED", "true")
    second = await client.post(
        "/api/v1/multi-orders",
        json=_body(restaurants[:2], payment_method="transfer"),
        headers=_headers(token),
    )
    assert second.status_code == 201, second.text
    second_id = uuid.UUID(second.json()["id"])
    record = ReceiptValidation(
        entity_type="multi_order_transfer",
        entity_id=second_id,
        file_url="/tmp/receipt.pdf",
        expected_amount=Decimal(second.json()["total"]),
        expected_kind="transfer_receipt",
        status="review",
        extracted={"trackingKey": "1122334455", "senderBank": "014"},
    )
    db_session.add(record)
    await db_session.commit()
    await multi_order_payment_service.settle_group_transfer(
        db_session, record, True
    )
    group = await db_session.get(OrderGroup, second_id)
    await db_session.refresh(group)
    assert group.payment_status == "approved"
    assert group.cep_status == "valid"
