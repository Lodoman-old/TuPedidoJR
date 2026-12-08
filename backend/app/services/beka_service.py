"""Integración BEKA (Beka Nice!): catálogo, envíos y webhook saliente."""
from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import hash_password
from app.db.session import async_session
from app.models.integration_business import IntegrationBusiness
from app.models.menu_category import MenuCategory
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.setting import Setting
from app.models.shipment import Shipment
from app.models.user import User
from app.services.geocode_service import geocode_address
from app.services.order_service import get_setting_value
from app.services.rounding import round_half_down

logger = logging.getLogger(__name__)

DEFAULT_API_KEY = "04680413fa644de8d22cf0632423fec597ad2b5df1e13085"
DEFAULT_WEBHOOK_URL = (
    "https://wl8dr1jp1qptcjkmr4bzskvc.31.97.12.7.sslip.io/api/tupedido/webhook"
)
DEFAULT_WEBHOOK_SECRET = "ec7feedb523dd4bafb69c7ac07f097d7"
BEKA_RESTAURANT_NAME = "Beka Nice!"
BEKA_RESTAURANT_SLUG = "beka-nice"
BEKA_CATEGORY_NAME = "Beka Nice!"

STATUS_MAP = {
    "pending": "PENDING",
    "awaiting_courier": "PENDING",
    "confirmed": "CONFIRMED",
    "preparing": "PREPARING",
    "ready": "READY",
    "picked_up": "IN_DELIVERY",
    "in_delivery": "IN_DELIVERY",
    "delivered": "DELIVERED",
    "completed": "DELIVERED",
    "cancelled": "CANCELLED",
}
PAYMENT_MAP = {
    "cash": "EFECTIVO",
    "transfer": "TRANSFERENCIA",
    "mp": "MERCADOPAGO",
    "mercadopago": "MERCADOPAGO",
    "card": "TARJETA",
    "online": "MERCADOPAGO",
}


def _money(value) -> Decimal:
    return round_half_down(Decimal(str(value or 0)))


def _price(value) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0)).quantize(
            Decimal("0.01")
        )
    except Exception:
        return Decimal("0.00")


def _iso(value: datetime | None) -> str | None:
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def validate_api_key(db: AsyncSession, provided: str | None) -> bool:
    expected = (
        await get_setting_value(db, "BEKA_API_KEY", DEFAULT_API_KEY)
    ).strip()
    return bool(provided) and secrets.compare_digest(provided.strip(), expected)


async def _find_beka_restaurant(db: AsyncSession) -> Restaurant | None:
    configured = (await get_setting_value(db, "BEKA_RESTAURANT_ID", "")).strip()
    if configured:
        try:
            restaurant = await db.get(Restaurant, UUID(configured))
            if restaurant:
                return restaurant
        except (ValueError, TypeError):
            pass
    return await db.scalar(
        select(Restaurant)
        .where(
            or_(
                Restaurant.slug.in_((BEKA_RESTAURANT_SLUG, "beka")),
                Restaurant.name.ilike("Beka Nice%"),
                Restaurant.name.ilike("BEKA%"),
            )
        )
        .order_by(Restaurant.created_at)
    )


async def ensure_beka_restaurant(db: AsyncSession) -> Restaurant:
    """Devuelve Beka Nice!; la crea solo si no existe en esta base."""
    restaurant = await _find_beka_restaurant(db)
    if restaurant is None:
        owner = await db.scalar(
            select(User).where(User.email == "beka-system@tupedidojr.com")
        )
        if owner is None:
            owner = User(
                name=BEKA_RESTAURANT_NAME,
                email="beka-system@tupedidojr.com",
                password_hash=hash_password(secrets.token_urlsafe(32)),
                is_active=True,
                is_superuser=False,
                is_guest=False,
                email_verified=True,
                phone_verified=True,
            )
            db.add(owner)
            await db.flush()
        restaurant = Restaurant(
            owner_id=owner.id,
            name=BEKA_RESTAURANT_NAME,
            description="Tienda Beka Nice! · compras en línea y entrega con TuPedidoJR",
            cuisine="Tienda",
            slug=BEKA_RESTAURANT_SLUG,
            delivery_mode="platform",
            delivery_enabled=True,
            business_type="store",
            catalog_enabled=True,
            accepts_custom_requests=True,
            appointments_enabled=False,
            pickup_enabled=True,
            status="active",
            approved_at=datetime.now(timezone.utc),
            approved_by=owner.id,
            public_page_enabled=True,
            location="SRID=4326;POINT(-100.9950 20.6435)",
            address="Beka Nice!, Santa Cruz de Juventino Rosas, Guanajuato",
            show_address=True,
            is_open=True,
            rating=Decimal("0.0"),
            delivery_radius_m=15000,
            delivery_fee=Decimal("0"),
            preparation_base_time_min=10,
            affiliation_expires_at=date.today() + timedelta(days=3650),
            reservations_enabled=False,
            payout_frequency_days=7,
        )
        db.add(restaurant)
        await db.flush()

    setting = await db.scalar(
        select(Setting).where(Setting.key == "BEKA_RESTAURANT_ID")
    )
    if setting:
        setting.value = str(restaurant.id)
    else:
        db.add(
            Setting(
                key="BEKA_RESTAURANT_ID",
                value=str(restaurant.id),
                description="Negocio local de Beka Nice!",
            )
        )
    await db.commit()
    await db.refresh(restaurant)
    return restaurant


async def resolve_business(db: AsyncSession, external_id) -> Restaurant:
    external = str(external_id)
    mapping = await db.scalar(
        select(IntegrationBusiness).where(
            IntegrationBusiness.provider == "beka",
            IntegrationBusiness.external_id == external,
        )
    )
    if mapping:
        restaurant = await db.get(Restaurant, mapping.restaurant_id)
        if restaurant:
            return restaurant

    # Primer negocio BEKA: se vincula automáticamente con Beka Nice!.
    # Los siguientes deben vincularse explícitamente para no mezclar catálogos.
    existing_count = await db.scalar(
        select(func.count(IntegrationBusiness.id)).where(
            IntegrationBusiness.provider == "beka"
        )
    )
    if existing_count == 0:
        restaurant = await ensure_beka_restaurant(db)
        db.add(
            IntegrationBusiness(
                provider="beka",
                external_id=external,
                restaurant_id=restaurant.id,
            )
        )
        await db.commit()
        return restaurant

    from fastapi import HTTPException

    raise HTTPException(
        status_code=409,
        detail=(
            "El negocio BEKA no está vinculado a una tienda de TuPedidoJR. "
            "Vincula su negocio_id con el restaurant_id correspondiente."
        ),
    )


async def link_business(
    db: AsyncSession,
    external_id,
    *,
    restaurant_id: UUID | None = None,
    restaurant_slug: str | None = None,
) -> dict:
    from fastapi import HTTPException

    restaurant = None
    if restaurant_id:
        restaurant = await db.get(Restaurant, restaurant_id)
    elif restaurant_slug:
        restaurant = await db.scalar(
            select(Restaurant).where(Restaurant.slug == restaurant_slug.strip())
        )
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio local no encontrado")

    external = str(external_id)
    mapping = await db.scalar(
        select(IntegrationBusiness).where(
            IntegrationBusiness.provider == "beka",
            IntegrationBusiness.external_id == external,
        )
    )
    if mapping:
        mapping.restaurant_id = restaurant.id
    else:
        mapping = IntegrationBusiness(
            provider="beka",
            external_id=external,
            restaurant_id=restaurant.id,
        )
        db.add(mapping)
    if restaurant.slug in (BEKA_RESTAURANT_SLUG, "beka") or restaurant.name.ilike(
        "Beka Nice%"
    ):
        setting = await db.scalar(
            select(Setting).where(Setting.key == "BEKA_RESTAURANT_ID")
        )
        if setting:
            setting.value = str(restaurant.id)
        else:
            db.add(
                Setting(
                    key="BEKA_RESTAURANT_ID",
                    value=str(restaurant.id),
                    description="Negocio local de Beka Nice!",
                )
            )
    await db.commit()
    await db.refresh(mapping)
    return {
        "negocio_id": external,
        "restaurant_id": str(restaurant.id),
        "restaurant_name": restaurant.name,
    }


async def _default_category(db: AsyncSession, restaurant: Restaurant) -> MenuCategory:
    category = await db.scalar(
        select(MenuCategory)
        .where(
            MenuCategory.restaurant_id == restaurant.id,
            MenuCategory.name == BEKA_CATEGORY_NAME,
        )
        .order_by(MenuCategory.created_at)
    )
    if category:
        return category
    category = MenuCategory(
        restaurant_id=restaurant.id,
        name=BEKA_CATEGORY_NAME,
        sort_order=0,
    )
    db.add(category)
    await db.flush()
    return category


async def upsert_catalog(db: AsyncSession, payload) -> list[dict]:
    restaurant = await resolve_business(db, payload.negocio_id)
    category = await _default_category(db, restaurant)
    existing = list(
        (
            await db.execute(
                select(MenuItem).where(MenuItem.restaurant_id == restaurant.id)
            )
        )
        .scalars()
        .all()
    )
    by_sku = {row.external_sku: row for row in existing if row.external_sku}
    incoming_skus: set[str] = set()
    result: list[tuple[str, str, MenuItem]] = []

    for item in payload.items:
        sku = item.sku.strip()
        incoming_skus.add(sku)
        status = item.availability_status
        price_note = (
            f"Bajo pedido · {item.lead_time_days} días"
            if status == "preorder"
            else None
        )
        menu_item = by_sku.get(sku)
        if menu_item is None:
            menu_item = MenuItem(
                restaurant_id=restaurant.id,
                category_id=category.id,
                name=item.nombre.strip(),
                price=_price(item.precio),
                image_url=(item.imagen or "").strip() or None,
                is_available=status != "out_of_stock",
                external_sku=sku,
                availability_status=status,
                lead_time_days=item.lead_time_days,
                price_note=price_note,
            )
            db.add(menu_item)
            by_sku[sku] = menu_item
        else:
            menu_item.name = item.nombre.strip()
            menu_item.price = _price(item.precio)
            if item.imagen:
                menu_item.image_url = item.imagen.strip()
            menu_item.is_available = status != "out_of_stock"
            menu_item.availability_status = status
            menu_item.lead_time_days = item.lead_time_days
            menu_item.price_note = price_note
            if not menu_item.category_id:
                menu_item.category_id = category.id
        result.append((sku, status, menu_item))

    if payload.reemplazar:
        for sku, menu_item in by_sku.items():
            if sku not in incoming_skus:
                menu_item.is_available = False
                menu_item.availability_status = "out_of_stock"

    await db.commit()
    return [
        {
            "sku": sku,
            "menu_item_id": str(menu_item.id),
            "availability_status": status,
        }
        for sku, status, menu_item in result
    ]


async def _resolve_delivery_point(body) -> tuple[float, float]:
    from fastapi import HTTPException

    client = body.cliente
    if client.lat is not None and client.lng is not None:
        if not (-90 <= client.lat <= 90 and -180 <= client.lng <= 180):
            raise HTTPException(status_code=400, detail="Coordenadas inválidas")
        return float(client.lat), float(client.lng)
    try:
        results = await geocode_address(client.direccion, limit=1)
    except Exception as exc:
        logger.exception("No se pudo geocodificar la dirección de BEKA")
        raise HTTPException(
            status_code=400,
            detail="No pudimos ubicar la dirección de entrega",
        ) from exc
    if not results:
        raise HTTPException(
            status_code=400,
            detail="No pudimos ubicar la dirección de entrega",
        )
    return float(results[0]["lat"]), float(results[0]["lng"])


async def create_delivery_shipment(db: AsyncSession, body) -> dict:
    from fastapi import HTTPException

    from app.services.shipment_service import (
        calculate_shipment_fees,
        new_delivery_code,
        new_pickup_code,
    )

    restaurant = await resolve_business(db, body.negocio_id)
    reference = body.referencia.strip()
    existing = await db.scalar(
        select(Shipment).where(
            Shipment.store_id == restaurant.id,
            Shipment.external_reference == reference,
        )
    )
    if existing:
        return {
            "envio_id": str(existing.id),
            "comision_plataforma": float(existing.platform_fee or 0),
        }

    lat, lng = await _resolve_delivery_point(body)
    fees = await calculate_shipment_fees(
        db,
        restaurant.id,
        lat,
        lng,
        collect_amount=0,
        shipping_paid_by="recipient" if body.cobrar_envio else "store",
    )
    commission = _price(
        await get_setting_value(db, "BEKA_PLATFORM_FEE", "15.0")
    )
    delivery_fee = _price(fees["delivery_fee"])
    amount_to_collect = delivery_fee if body.cobrar_envio else Decimal("0")
    store_charge = commission + (Decimal("0") if body.cobrar_envio else delivery_fee)
    notes = (body.notas or "").strip()
    package = (
        f"Beka Nice! · {reference} · Producto ${_price(body.subtotal_producto):,.2f}"
    )
    if notes:
        package = f"{package} · {notes}"

    shipment = Shipment(
        store_id=restaurant.id,
        created_by_id=restaurant.owner_id,
        status="pending",
        recipient_name=body.cliente.nombre.strip(),
        recipient_phone=body.cliente.telefono.strip(),
        delivery_address=body.cliente.direccion.strip(),
        delivery_location=f"SRID=4326;POINT({lng} {lat})",
        package_description=package[:2000],
        declared_value=_price(body.subtotal_producto),
        collect_amount=Decimal("0"),
        amount_to_collect=amount_to_collect,
        shipping_paid_by="recipient" if body.cobrar_envio else "store",
        delivery_fee=delivery_fee,
        platform_fee=commission,
        distance_km=fees["distance_km"],
        store_charge=store_charge,
        store_credit=Decimal("0"),
        payment_status="pending" if store_charge > 0 else "not_required",
        cod_status="pending" if amount_to_collect > 0 else "not_required",
        pickup_code=new_pickup_code(),
        delivery_code=new_delivery_code(),
        external_reference=reference,
    )
    db.add(shipment)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        existing = await db.scalar(
            select(Shipment).where(
                Shipment.store_id == restaurant.id,
                Shipment.external_reference == reference,
            )
        )
        if existing:
            return {
                "envio_id": str(existing.id),
                "comision_plataforma": float(existing.platform_fee or 0),
            }
        raise
    await db.refresh(shipment)
    try:
        from app.services.push_service import schedule_new_shipment

        schedule_new_shipment(str(shipment.id))
    except Exception:
        logger.debug("No se pudo programar el aviso del envío BEKA")
    return {
        "envio_id": str(shipment.id),
        "comision_plataforma": float(commission),
    }


async def build_order_payload(db: AsyncSession, order: Order) -> dict | None:
    menu_ids = {item.menu_item_id for item in order.items if item.menu_item_id}
    if not menu_ids:
        return None
    menu_rows = list(
        (
            await db.execute(select(MenuItem).where(MenuItem.id.in_(menu_ids)))
        )
        .scalars()
        .all()
    )
    menu_by_id = {row.id: row for row in menu_rows}
    items = []
    for item in order.items:
        menu = menu_by_id.get(item.menu_item_id)
        if not menu or not menu.external_sku:
            continue
        items.append(
            {
                "sku": menu.external_sku,
                "nombre": item.name,
                "cantidad": int(item.quantity or 0),
                "precio_unitario": float(_price(item.unit_price)),
            }
        )
    if not items:
        return None

    customer = await db.get(User, order.user_id) if order.user_id else None
    paid = order.payment_status in ("approved", "paid") or (
        order.payment_method == "cash"
        and order.status in ("delivered", "completed")
    )
    return {
        "order_id": str(order.id),
        "cliente": {
            "nombre": customer.name if customer else "",
            "telefono": (customer.phone if customer else None) or "",
            "direccion": order.delivery_address or "",
        },
        "items": items,
        "subtotal": float(_price(order.subtotal)),
        "envio": float(_price(order.delivery_fee)),
        "descuento": float(_price(order.discount_amount)),
        "total": float(_price(order.total)),
        "pagado": bool(paid),
        "estado": STATUS_MAP.get(order.status, order.status.upper()),
        "metodo_pago": PAYMENT_MAP.get(
            (order.payment_method or "").lower(), (order.payment_method or "").upper()
        ),
        "comision_plataforma": float(
            _price((order.platform_commission or 0) + (order.flat_usage_fee or 0))
        ),
        "fecha": _iso(order.placed_at),
    }


async def get_orders(db: AsyncSession, restaurant_id, since: datetime) -> list[dict]:
    rows = (
        await db.execute(
            select(Order)
            .where(
                Order.restaurant_id == restaurant_id,
                Order.updated_at >= since,
            )
            .options(selectinload(Order.items))
            .order_by(Order.placed_at.desc())
            .limit(1000)
        )
    ).scalars().all()
    result = []
    for order in rows:
        payload = await build_order_payload(db, order)
        if payload:
            result.append(payload)
    return result


async def _post_webhook(payload: dict) -> None:
    async with async_session() as db:
        url = (
            await get_setting_value(db, "BEKA_WEBHOOK_URL", DEFAULT_WEBHOOK_URL)
        ).strip()
        secret = (
            await get_setting_value(
                db, "BEKA_WEBHOOK_SECRET", DEFAULT_WEBHOOK_SECRET
            )
        ).strip()
    headers = {"X-Beka-Secret": secret, "Content-Type": "application/json"}
    last_error = None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(url, json=payload, headers=headers)
            if response.status_code < 400:
                return
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        except Exception as exc:
            last_error = str(exc)
        if attempt < 2:
            await asyncio.sleep(1 + attempt)
    logger.warning("No se pudo enviar el webhook BEKA: %s", last_error)


async def send_order_webhook(order_id: str) -> None:
    try:
        async with async_session() as db:
            enabled = (
                await get_setting_value(db, "BEKA_WEBHOOK_ENABLED", "false")
            ).lower() == "true"
            if not enabled:
                return
            order = await db.scalar(
                select(Order)
                .where(Order.id == UUID(str(order_id)))
                .options(selectinload(Order.items))
            )
            if not order:
                return
            payload = await build_order_payload(db, order)
            if not payload:
                return
        await _post_webhook(payload)
    except Exception:
        logger.exception("Webhook BEKA falló para el pedido %s", order_id)


def schedule_beka_order_webhook(order_id: str) -> None:
    try:
        asyncio.create_task(send_order_webhook(str(order_id)))
    except RuntimeError:
        logger.debug("No hay event loop para el webhook BEKA")
