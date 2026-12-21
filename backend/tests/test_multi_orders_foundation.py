"""Base de pedidos multinegocio: pedido padre y subpedidos."""
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.v1.settings import KNOWN_SETTINGS
from app.core.security import decode_access_token
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.restaurant import Restaurant


async def test_order_group_links_child_orders_without_touching_single_orders(
    client, db_session,
):
    owner = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Owner Multi",
            "email": "multi-owner@test.com",
            "password": "pass1234",
        },
    )
    owner_id = uuid.UUID(decode_access_token(owner.json()["access_token"])["sub"])
    customer = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cliente Multi",
            "email": "multi-client@test.com",
            "password": "pass1234",
        },
    )
    customer_id = uuid.UUID(
        decode_access_token(customer.json()["access_token"])["sub"]
    )
    restaurant = Restaurant(
        id=uuid.uuid4(),
        name="Negocio Multi",
        owner_id=owner_id,
        location="SRID=4326;POINT(-99.13 19.43)",
        address="Calle 1",
        is_open=True,
        status="active",
        affiliation_expires_at=date.today() + timedelta(days=365),
    )
    db_session.add(restaurant)
    await db_session.commit()

    now = datetime.now(timezone.utc)
    group = OrderGroup(
        user_id=customer_id,
        status="pending",
        delivery_address="Calle Principal 123",
        delivery_location="SRID=4326;POINT(-99.13 19.43)",
        subtotal=200,
        delivery_total=25,
        service_fee=5,
        total=230,
        payment_method="transfer",
        payment_status="pending",
        placed_at=now,
    )
    db_session.add(group)
    await db_session.flush()

    child = Order(
        id=uuid.uuid4(),
        user_id=customer_id,
        restaurant_id=restaurant.id,
        parent_order_id=group.id,
        status="pending",
        subtotal=200,
        delivery_fee=25,
        total=230,
        delivery_address="Calle Principal 123",
        delivery_location="SRID=4326;POINT(-99.13 19.43)",
        payment_method="transfer",
        payment_status="pending",
        placed_at=now,
        referral_credit_amount=0,
        membership_discount=0,
    )
    normal = Order(
        id=uuid.uuid4(),
        user_id=customer_id,
        restaurant_id=restaurant.id,
        status="pending",
        subtotal=100,
        delivery_fee=25,
        total=125,
        delivery_address="Calle Principal 123",
        delivery_location="SRID=4326;POINT(-99.13 19.43)",
        payment_method="cash",
        payment_status="pending",
        placed_at=now,
        referral_credit_amount=0,
        membership_discount=0,
    )
    db_session.add_all([child, normal])
    await db_session.commit()

    loaded = await db_session.scalar(
        select(OrderGroup)
        .where(OrderGroup.id == group.id)
        .options(selectinload(OrderGroup.orders))
    )
    assert loaded is not None
    assert loaded.payment_method == "transfer"
    assert [order.id for order in loaded.orders] == [child.id]
    assert loaded.orders[0].parent_order_id == group.id

    single = await db_session.get(Order, normal.id)
    assert single.parent_order_id is None


async def test_multi_business_settings_defaults():
    assert KNOWN_SETTINGS["MULTI_BUSINESS_ORDERS_ENABLED"]["default"] == "false"
    assert KNOWN_SETTINGS["MULTI_BUSINESS_MAX_BUSINESSES"]["default"] == "3"
    assert KNOWN_SETTINGS["MULTI_BUSINESS_EXTRA_FEE"]["default"] == "10.0"
