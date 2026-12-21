from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app

TEST_DATABASE_URL = settings.DATABASE_URL + "_test"

engine = create_async_engine(TEST_DATABASE_URL, echo=False, poolclass=NullPool)


async def _ensure_test_database() -> None:
    """Create the test database on the server if it does not exist yet."""
    url = make_url(TEST_DATABASE_URL)
    admin_engine = create_async_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    try:
        async with admin_engine.connect() as conn:
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": url.database},
            )
            if not exists:
                await conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    finally:
        await admin_engine.dispose()


@pytest_asyncio.fixture(scope="session", autouse=True)
async def setup_db():
    await _ensure_test_database()
    async with engine.begin() as conn:
        # PostGIS types (geography) are required by the models.
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def clean_db():
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM delivery_locations"))
        await conn.execute(text("DELETE FROM restaurant_adjustments"))
        await conn.execute(text("DELETE FROM delivery_incidents"))
        await conn.execute(text("DELETE FROM cash_advances"))
        await conn.execute(text("DELETE FROM store_requests"))
        await conn.execute(text("DELETE FROM analytics_events"))
        await conn.execute(text("DELETE FROM reviews"))
        await conn.execute(text("DELETE FROM order_chat_messages"))
        await conn.execute(text("DELETE FROM booking_chat_messages"))
        await conn.execute(text("DELETE FROM service_chat_messages"))
        await conn.execute(text("DELETE FROM order_items"))
        await conn.execute(text("UPDATE delivery_persons SET current_order_id = NULL"))
        await conn.execute(text("DELETE FROM orders"))
        await conn.execute(text("DELETE FROM order_groups"))
        await conn.execute(text("DELETE FROM delivery_surcharges"))
        await conn.execute(text("DELETE FROM delivery_payouts"))
        await conn.execute(text("DELETE FROM restaurant_payouts"))
        await conn.execute(text("DELETE FROM cash_advances"))
        await conn.execute(text("DELETE FROM mandados"))
        await conn.execute(text("DELETE FROM shipments"))
        await conn.execute(text("DELETE FROM receipt_validations"))
        await conn.execute(text("DELETE FROM membership_delivery_uses"))
        await conn.execute(text("DELETE FROM user_memberships"))
        await conn.execute(text("DELETE FROM membership_plans"))
        await conn.execute(text("DELETE FROM balance_payments"))
        await conn.execute(text("DELETE FROM reservations"))
        await conn.execute(text("DELETE FROM delivery_persons"))
        await conn.execute(text("DELETE FROM menu_items"))
        await conn.execute(text("DELETE FROM menu_categories"))
        await conn.execute(text("DELETE FROM restaurant_schedules"))
        await conn.execute(text("DELETE FROM coupons"))
        await conn.execute(text("DELETE FROM anonymous_carts"))
        await conn.execute(text("DELETE FROM restaurants"))
        await conn.execute(text("DELETE FROM settings"))
        from app.services import storage_service
        storage_service.reset_cache()
        await conn.execute(text("DELETE FROM daily_visits"))
        await conn.execute(text("DELETE FROM courier_sos"))
        await conn.execute(text("DELETE FROM users"))
        await conn.execute(text("DELETE FROM postal_code_areas"))
        await conn.execute(text("DELETE FROM colonia_areas"))
        await conn.execute(text("DELETE FROM ageb_areas"))
        await conn.execute(text("DELETE FROM security_events"))
        await conn.execute(text("DELETE FROM blocked_ips"))


@pytest_asyncio.fixture(autouse=True)
async def reset_security_guard():
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.services.security_service import security_guard

    security_guard.configure(
        async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    )
    security_guard.reset()
    yield
    security_guard.reset()


async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        try:
            yield session
        finally:
            await session.close()


app.dependency_overrides[get_db] = override_get_db


@pytest_asyncio.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session


@pytest.fixture
def session_factory():
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture(autouse=True)
def patch_beka_session(session_factory, monkeypatch):
    """Las tareas de BEKA deben usar la base de pruebas, no la de desarrollo."""
    from app.services import beka_service, push_service

    monkeypatch.setattr(beka_service, "async_session", session_factory)
    monkeypatch.setattr(push_service, "async_session", session_factory)
    yield


@pytest.fixture(autouse=True)
def disable_beka_background(monkeypatch):
    """Evita tareas de webhook concurrentes durante las pruebas."""
    from app.services import beka_service
    from app.services import order_transfer_service
    from app.api.v1 import orders as orders_api

    noop = lambda *args, **kwargs: None
    monkeypatch.setattr(beka_service, "schedule_beka_order_webhook", noop)
    monkeypatch.setattr(order_transfer_service, "schedule_beka_order_webhook", noop)
    monkeypatch.setattr(orders_api, "schedule_beka_order_webhook", noop)
    yield
