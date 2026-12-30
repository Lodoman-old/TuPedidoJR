"""Pedidos multinegocio: un pedido padre con subpedidos por negocio."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.constants import OrderStatus
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.order_item import OrderItem
from app.models.order_item_option import OrderItemOption
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services import membership_service
from app.services.coupon_service import record_redemption
from app.services.coverage_service import ensure_coverage
from app.services.estimation_service import calculate_estimated_time
from app.services.inventory_service import reserve_for_order
from app.services.location_validation_service import validate_delivery_location
from app.services.loyalty_service import apply_redemption, preview_redemption
from app.services.order_service import (
    calculate_order_totals,
    get_int_setting,
    get_setting_value,
    resolve_item_options,
)
from app.services.referral_service import apply_credit, preview_credit
from app.services.rounding import round_half_down
from app.services.schedule_service import restaurant_open_state, sales_pause_status

logger = logging.getLogger(__name__)
DEFAULT_EMAIL_GRACE_ORDERS = 3


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _money_str(value) -> str:
    return f"{_money(value):.2f}"


async def _decimal_setting(
    db: AsyncSession, key: str, default: str
) -> Decimal:
    raw = await get_setting_value(db, key, default)
    try:
        return max(round_half_down(Decimal(str(raw))), Decimal("0.00"))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


async def _multi_config(db: AsyncSession) -> dict:
    enabled = (
        await get_setting_value(db, "MULTI_BUSINESS_ORDERS_ENABLED", "false")
    ).strip().lower() == "true"
    if not enabled:
        raise HTTPException(
            status_code=400,
            detail="Los pedidos multinegocio no están habilitados por el momento.",
        )
    max_businesses = await get_int_setting(
        db, "MULTI_BUSINESS_MAX_BUSINESSES", 3
    )
    if max_businesses < 2:
        raise HTTPException(
            status_code=400,
            detail="La configuración de pedidos multinegocio no permite suficientes negocios.",
        )
    extra_fee = await _decimal_setting(db, "MULTI_BUSINESS_EXTRA_FEE", "10.0")
    base_fee = await _decimal_setting(db, "DELIVERY_BASE_FEE", "25.0")
    max_distance_km = await _decimal_setting(db, "DELIVERY_MAX_KM", "12.0")
    return {
        "max_businesses": max_businesses,
        "extra_fee": extra_fee,
        "base_fee": base_fee,
        "max_distance_km": max_distance_km,
    }


def _parse_uuid(value, detail: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=detail) from exc


def _validate_business_list(body_businesses, max_businesses: int):
    if len(body_businesses) < 2:
        raise HTTPException(
            status_code=400,
            detail="Un pedido multinegocio debe incluir al menos 2 negocios.",
        )
    if len(body_businesses) > max_businesses:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Un pedido multinegocio puede incluir máximo {max_businesses} negocios."
            ),
        )
    ids = []
    seen = set()
    for business in body_businesses:
        rid = _parse_uuid(business.restaurant_id, "Negocio inválido")
        key = str(rid)
        if key in seen:
            raise HTTPException(
                status_code=400,
                detail="Agrupa los productos de cada negocio en una sola sección.",
            )
        seen.add(key)
        ids.append(rid)
    coupon_codes = {
        (business.coupon_code or "").strip().upper()
        for business in body_businesses
        if (business.coupon_code or "").strip()
    }
    if len(coupon_codes) != len(
        [
            business
            for business in body_businesses
            if (business.coupon_code or "").strip()
        ]
    ):
        raise HTTPException(
            status_code=400,
            detail="Un cupón solo puede usarse en un negocio por pedido.",
        )
    return ids


async def _email_verification_block(db: AsyncSession, user: User) -> str | None:
    if user.email_verified or user.is_superuser:
        return None
    required = (
        await get_setting_value(db, "REQUIRE_EMAIL_VERIFICATION", "false")
    ).strip().lower() == "true"
    if required:
        return (
            "Confirma tu correo antes de hacer tu pedido. "
            "Revisa tu bandeja o usa «Reenviar correo» en el aviso superior."
        )
    try:
        grace = int(
            (
                await get_setting_value(
                    db,
                    "EMAIL_VERIFICATION_GRACE_ORDERS",
                    str(DEFAULT_EMAIL_GRACE_ORDERS),
                )
            ).strip()
        )
    except (TypeError, ValueError):
        grace = DEFAULT_EMAIL_GRACE_ORDERS
    grace = max(0, grace)
    if grace <= 0:
        return (
            "Confirma tu correo antes de hacer tu pedido. "
            "Revisa tu bandeja o usa «Reenviar correo» en el aviso superior."
        )
    used = int(
        await db.scalar(
            select(func.count(Order.id)).where(
                Order.user_id == user.id,
                Order.parent_order_id.is_(None),
                Order.status != OrderStatus.CANCELLED.value,
            )
        )
        or 0
    )
    if used < grace:
        return None
    return (
        f"Llegaste al límite de {grace} pedidos sin confirmar tu correo. "
        "Confírmalo para seguir pidiendo: revisa tu bandeja o usa "
        "«Reenviar correo» en el aviso superior."
    )


async def _load_restaurants(
    db: AsyncSession, user: User, body_businesses, *, check_open: bool
) -> dict[str, Restaurant]:
    ids = _validate_business_list(body_businesses, (await _multi_config(db))["max_businesses"])
    rows = (
        await db.execute(select(Restaurant).where(Restaurant.id.in_(ids)))
    ).scalars().all()
    by_id = {str(restaurant.id): restaurant for restaurant in rows}
    ordered: dict[str, Restaurant] = {}
    for rid in ids:
        restaurant = by_id.get(str(rid))
        if not restaurant:
            raise HTTPException(
                status_code=404,
                detail="Uno de los negocios del pedido no existe.",
            )
        if restaurant.status != "active" and not user.is_superuser:
            raise HTTPException(
                status_code=409,
                detail=f"{restaurant.name} todavía no está activo.",
            )
        if not getattr(restaurant, "delivery_enabled", True):
            raise HTTPException(
                status_code=400,
                detail=f"{restaurant.name} no tiene reparto a domicilio.",
            )
        if restaurant.delivery_mode != "platform":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{restaurant.name} usa reparto propio. "
                    "Los pedidos multinegocio solo incluyen negocios con reparto de TuPedidoJR."
                ),
            )
        if check_open and not user.is_superuser:
            pause = await sales_pause_status(db, restaurant)
            if pause["sales_paused"]:
                raise HTTPException(
                    status_code=409,
                    detail=f"{restaurant.name}: {pause['message']}",
                )
            state = await restaurant_open_state(db, restaurant)
            if not restaurant.is_open:
                raise HTTPException(
                    status_code=409,
                    detail=f"{restaurant.name} no está recibiendo pedidos en este momento.",
                )
            if (
                state["has_schedule"] or state.get("closure_active")
            ) and not state["is_open_now"]:
                raise HTTPException(
                    status_code=409,
                    detail=f"{restaurant.name} está cerrado. {state['message']}",
                )
        ordered[str(rid)] = restaurant
    return ordered


async def _build_business_rows(
    db: AsyncSession,
    user: User,
    body,
    restaurants: dict[str, Restaurant],
    lat: float,
    lng: float,
    config: dict,
) -> list[dict]:
    rows: list[dict] = []
    max_distance_km = config["max_distance_km"]
    for business in body.businesses:
        restaurant = restaurants[str(_parse_uuid(business.restaurant_id, "Negocio inválido"))]
        menu_ids = [item.menu_item_id for item in business.items]
        parsed_menu_ids = []
        for menu_id in menu_ids:
            parsed_menu_ids.append(_parse_uuid(menu_id, "Producto inválido"))
        menu_rows = (
            await db.execute(
                select(MenuItem).where(MenuItem.id.in_(parsed_menu_ids))
            )
        ).scalars().all()
        menu_map = {str(item.id): item for item in menu_rows}
        items_data = []
        for item in business.items:
            menu_item = menu_map.get(str(_parse_uuid(item.menu_item_id, "Producto inválido")))
            if not menu_item:
                raise HTTPException(
                    status_code=400,
                    detail="Uno de los productos ya no está disponible",
                )
            if menu_item.restaurant_id != restaurant.id:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Uno de los productos no pertenece a {restaurant.name}."
                    ),
                )
            try:
                unit_price, selected = await resolve_item_options(
                    db, menu_item, item.option_ids
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            items_data.append({
                "menu_item": menu_item,
                "item": item,
                "unit_price": unit_price,
                "options": selected,
            })

        (
            subtotal,
            route_delivery_fee,
            discount,
            _total_unused,
            coupon,
            platform_commission,
            _flat_unused,
            _earnings_unused,
            distance_km,
            coupon_error,
            _guest_extra_unused,
            _surcharge_unused,
            _surcharge_total_unused,
            _surcharge_courier_unused,
            _surcharge_platform_unused,
        ) = await calculate_order_totals(
            db,
            restaurant,
            items_data,
            business.coupon_code,
            delivery_lat=lat,
            delivery_lng=lng,
            tip_amount=Decimal("0"),
            pickup=False,
            is_guest=bool(user.is_guest),
            user_id=user.id,
            apply_surcharge=False,
        )
        if coupon_error:
            raise HTTPException(status_code=400, detail=coupon_error)
        if (
            distance_km is not None
            and max_distance_km > 0
            and Decimal(str(distance_km)) > max_distance_km
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{restaurant.name} está fuera de la cobertura máxima de entrega "
                    f"({float(max_distance_km):.1f} km)."
                ),
            )
        estimated_min = await calculate_estimated_time(
            db, restaurant, items_data, lng, lat, pickup=False
        )
        rows.append({
            "restaurant": restaurant,
            "items_data": items_data,
            "coupon_code": business.coupon_code,
            "coupon": coupon,
            "subtotal": _money(subtotal),
            "discount": _money(discount),
            "platform_commission": _money(platform_commission),
            "route_fee": _money(route_delivery_fee),
            "distance_km": distance_km,
            "estimated_delivery_min": estimated_min,
            "has_open_price": any(
                entry["menu_item"].open_price for entry in items_data
            ),
        })
    return rows


async def _price(
    db: AsyncSession,
    user: User,
    body,
    *,
    apply_points: bool,
    lat: float,
    lng: float,
    config: dict | None = None,
    check_open: bool = False,
) -> dict:
    config = config or await _multi_config(db)
    if body.payment_method not in ("cash", "transfer"):
        raise HTTPException(
            status_code=400,
            detail="Método de pago no válido. Usa transferencia o efectivo.",
        )
    if body.delivery_location is None:
        raise HTTPException(status_code=400, detail="Falta la ubicación de entrega")
    restaurants = await _load_restaurants(
        db, user, body.businesses, check_open=check_open
    )
    rows = await _build_business_rows(db, user, body, restaurants, lat, lng, config)
    if any(row["has_open_price"] for row in rows) and body.payment_method != "cash":
        raise HTTPException(
            status_code=400,
            detail=(
                "El pedido incluye productos con precio abierto. "
                "Debe pagarse en efectivo."
            ),
        )

    # El componente base conserva la tarifa normal por distancia del negocio
    # más lejano (radio incluido + km adicionales); los negocios extra agregan
    # el cargo fijo por recolección adicional.
    base_fee = _money(
        max(
            (row["route_fee"] for row in rows),
            default=config["base_fee"],
        )
    )
    extra_fee = config["extra_fee"]
    delivery_total = _money(base_fee + extra_fee * (len(rows) - 1))
    service_fee = await _decimal_setting(db, "APP_FLAT_USAGE_FEE", "5.0")
    guest_service_fee = (
        await _decimal_setting(db, "APP_GUEST_SERVICE_FEE", "1.0")
        if user.is_guest
        else Decimal("0.00")
    )
    tip_total = round_half_down(Decimal(body.tip_amount or 0))
    if tip_total < 0:
        tip_total = Decimal("0.00")

    from app.services.delivery_surcharge_service import get_active_surcharge

    surcharge = await get_active_surcharge(db)
    surcharge_total = _money(surcharge.amount) if surcharge else Decimal("0.00")
    surcharge_courier = (
        _money(surcharge.courier_amount) if surcharge else Decimal("0.00")
    )
    surcharge_platform = (
        _money(surcharge.platform_amount) if surcharge else Decimal("0.00")
    )

    subtotal_total = _money(sum(row["subtotal"] for row in rows))
    discount_total = _money(sum(row["discount"] for row in rows))
    allocated_tip = Decimal("0.00")
    for index, row in enumerate(rows):
        row["delivery_fee"] = _money(base_fee if index == 0 else extra_fee)
        if index == len(rows) - 1:
            row["tip_amount"] = _money(tip_total - allocated_tip)
        else:
            portion = (
                round_half_down(tip_total * row["subtotal"] / subtotal_total)
                if subtotal_total > 0
                else Decimal("0.00")
            )
            row["tip_amount"] = _money(portion)
            allocated_tip += row["tip_amount"]
        row["delivery_earnings"] = _money(
            row["delivery_fee"]
            + row["tip_amount"]
            + (surcharge_courier if index == 0 else Decimal("0.00"))
        )
        row["total"] = _money(
            max(
                row["subtotal"] + row["delivery_fee"] - row["discount"]
                + row["tip_amount"],
                Decimal("0.00"),
            )
        )

    total_before_discounts = _money(
        subtotal_total
        - discount_total
        + delivery_total
        + service_fee
        + guest_service_fee
        + tip_total
        + surcharge_total
    )
    points_base = max(subtotal_total - discount_total, Decimal("0.00"))
    if apply_points:
        points_redeemed, loyalty_discount = await apply_redemption(
            db, user, body.points_to_redeem, points_base
        )
    else:
        points_redeemed, loyalty_discount = await preview_redemption(
            db, user, body.points_to_redeem, points_base
        )
    loyalty_discount = _money(loyalty_discount)
    total_after_loyalty = max(
        total_before_discounts - loyalty_discount, Decimal("0.00")
    )
    referral_credit_preview = _money(
        await preview_credit(db, user, total_after_loyalty)
    )
    total_after_referral = max(
        total_after_loyalty - referral_credit_preview, Decimal("0.00")
    )
    max_distance = max(
        (
            Decimal(str(row["distance_km"]))
            for row in rows
            if row["distance_km"] is not None
        ),
        default=None,
    )
    membership, membership_discount = await membership_service.preview_delivery(
        db,
        user,
        subtotal_total,
        base_fee,
        float(max_distance) if max_distance is not None else None,
        platform_delivery=True,
    )
    membership_discount = _money(membership_discount)
    total = max(total_after_referral - membership_discount, Decimal("0.00"))
    return {
        "config": config,
        "rows": rows,
        "restaurants": restaurants,
        "subtotal": subtotal_total,
        "discount_total": discount_total,
        "delivery_total": delivery_total,
        "service_fee": _money(service_fee),
        "guest_service_fee": _money(guest_service_fee),
        "tip_total": _money(tip_total),
        "points_redeemed": int(points_redeemed),
        "loyalty_discount": loyalty_discount,
        "total_after_loyalty": _money(total_after_loyalty),
        "referral_credit_preview": referral_credit_preview,
        "membership": membership,
        "membership_discount": membership_discount,
        "max_distance": max_distance,
        "surcharge": surcharge,
        "surcharge_total": surcharge_total,
        "surcharge_courier": surcharge_courier,
        "surcharge_platform": surcharge_platform,
        "total": _money(total),
    }


def _preview_payload(priced: dict, payment_method: str) -> dict:
    return {
        "preview": True,
        "payment_method": payment_method,
        "subtotal": _money_str(priced["subtotal"]),
        "discount_total": _money_str(priced["discount_total"]),
        "delivery_total": _money_str(priced["delivery_total"]),
        "service_fee": _money_str(priced["service_fee"]),
        "guest_service_fee": _money_str(priced["guest_service_fee"]),
        "tip_amount": _money_str(priced["tip_total"]),
        "points_redeemed": priced["points_redeemed"],
        "loyalty_discount": _money_str(priced["loyalty_discount"]),
        "referral_credit_amount": _money_str(
            priced["referral_credit_preview"]
        ),
        "membership_discount": _money_str(priced["membership_discount"]),
        "surcharge_label": (
            priced["surcharge"].label if priced.get("surcharge") else None
        ),
        "surcharge_total": _money_str(priced["surcharge_total"]),
        "surcharge_courier": _money_str(priced["surcharge_courier"]),
        "surcharge_platform": _money_str(priced["surcharge_platform"]),
        "total": _money_str(priced["total"]),
        "total_to_pay": _money_str(priced["total"]),
        "max_businesses": priced["config"]["max_businesses"],
        "extra_fee": _money_str(priced["config"]["extra_fee"]),
        "businesses": [
            {
                "restaurant_id": str(row["restaurant"].id),
                "restaurant_name": row["restaurant"].name,
                "subtotal": _money_str(row["subtotal"]),
                "discount_amount": _money_str(row["discount"]),
                "delivery_fee": _money_str(row["delivery_fee"]),
                "platform_commission": _money_str(row["platform_commission"]),
                "delivery_earnings": _money_str(row["delivery_earnings"]),
                "tip_amount": _money_str(row["tip_amount"]),
                "total": _money_str(row["total"]),
                "delivery_distance_km": row["distance_km"],
                "estimated_delivery_min": row["estimated_delivery_min"],
                "coupon_code": (
                    row["coupon_code"].strip().upper()
                    if row["coupon_code"]
                    else None
                ),
            }
            for row in priced["rows"]
        ],
    }


def _group_payload(group: OrderGroup, orders: list[Order], restaurants: dict) -> dict:
    points_redeemed = sum(int(order.points_redeemed or 0) for order in orders)
    return {
        "id": str(group.id),
        "user_id": str(group.user_id),
        "status": group.status,
        "payment_method": group.payment_method,
        "payment_status": group.payment_status,
        "cep_status": group.cep_status,
        "transfer_tracking_key": group.transfer_tracking_key,
        "subtotal": _money_str(group.subtotal),
        "delivery_total": _money_str(group.delivery_total),
        "service_fee": _money_str(group.service_fee),
        "guest_service_fee": _money_str(group.guest_service_fee),
        "tip_amount": _money_str(group.tip_amount),
        "points_redeemed": points_redeemed,
        "loyalty_discount": _money_str(group.loyalty_discount),
        "referral_credit_amount": _money_str(
            group.referral_credit_amount
        ),
        "membership_discount": _money_str(group.membership_discount),
        "surcharge_id": str(group.surcharge_id) if group.surcharge_id else None,
        "surcharge_label": group.surcharge_label,
        "surcharge_total": _money_str(group.surcharge_total),
        "surcharge_courier": _money_str(group.surcharge_courier),
        "surcharge_platform": _money_str(group.surcharge_platform),
        "total": _money_str(group.total),
        "total_to_pay": _money_str(group.total_to_pay),
        "delivery_address": group.delivery_address,
        "notes": group.notes,
        "placed_at": group.placed_at.isoformat() if group.placed_at else None,
        "businesses": [
            {
                "order_id": str(order.id),
                "restaurant_id": str(order.restaurant_id),
                "restaurant_name": (
                    restaurants.get(str(order.restaurant_id)).name
                    if restaurants.get(str(order.restaurant_id))
                    else None
                ),
                "status": order.status,
                "subtotal": _money_str(order.subtotal),
                "discount_amount": _money_str(order.discount_amount),
                "delivery_fee": _money_str(order.delivery_fee),
                "platform_commission": _money_str(order.platform_commission),
                "delivery_earnings": _money_str(order.delivery_earnings),
                "tip_amount": _money_str(order.tip_amount),
                "total": _money_str(order.total),
                "estimated_delivery_min": order.estimated_delivery_min,
                "delivery_distance_km": order.delivery_distance_km,
                "coupon_code": order.coupon_code,
            }
            for order in orders
        ],
    }


async def _serialize_group(db: AsyncSession, group: OrderGroup) -> dict:
    orders = list(
        (
            await db.execute(
                select(Order)
                .where(Order.parent_order_id == group.id)
                .order_by(Order.created_at, Order.id)
            )
        ).scalars().all()
    )
    restaurant_ids = [order.restaurant_id for order in orders]
    restaurants = {}
    if restaurant_ids:
        rows = (
            await db.execute(
                select(Restaurant).where(Restaurant.id.in_(restaurant_ids))
            )
        ).scalars().all()
        restaurants = {str(row.id): row for row in rows}
    return _group_payload(group, orders, restaurants)


async def preview_multi_order(
    db: AsyncSession, user: User, body
) -> dict:
    config = await _multi_config(db)
    if body.delivery_location is None:
        raise HTTPException(status_code=400, detail="Falta la ubicación de entrega")
    lat, lng = body.delivery_location.lat, body.delivery_location.lng
    await ensure_coverage(db, lat, lng)
    priced = await _price(
        db,
        user,
        body,
        apply_points=False,
        lat=lat,
        lng=lng,
        config=config,
        check_open=False,
    )
    return _preview_payload(priced, body.payment_method)


async def create_multi_order(
    db: AsyncSession, user: User, body
) -> dict:
    config = await _multi_config(db)
    if body.payment_method not in ("cash", "transfer"):
        raise HTTPException(
            status_code=400,
            detail="Método de pago no válido. Usa transferencia o efectivo.",
        )
    if body.payment_method == "transfer":
        transfer_enabled = (
            await get_setting_value(db, "TRANSFER_ENABLED", "false")
        ).lower() == "true"
        if not transfer_enabled:
            raise HTTPException(
                status_code=400,
                detail="La transferencia está deshabilitada por el momento. Paga en efectivo al recibir.",
            )
        pending_group = await db.scalar(
            select(OrderGroup.id)
            .where(
                OrderGroup.user_id == user.id,
                OrderGroup.payment_method == "transfer",
                OrderGroup.payment_status != "approved",
                OrderGroup.status != "cancelled",
            )
            .limit(1)
        )
        pending_order = await db.scalar(
            select(Order.id)
            .where(
                Order.user_id == user.id,
                Order.parent_order_id.is_(None),
                Order.payment_method == "transfer",
                Order.payment_status != "approved",
                Order.status != "cancelled",
            )
            .limit(1)
        )
        if pending_group or pending_order:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Ya tienes un pedido por transferencia pendiente. "
                    "Termina ese pago, cámbialo a efectivo o cancélalo antes "
                    "de crear otro."
                ),
            )
    if not user.is_superuser:
        email_block = await _email_verification_block(db, user)
        if email_block:
            raise HTTPException(status_code=403, detail=email_block)
    if user.is_guest and not user.phone_verified:
        raise HTTPException(
            status_code=403,
            detail="Confirma tu teléfono por WhatsApp antes de hacer el pedido.",
        )
    if not body.delivery_address or body.delivery_location is None:
        raise HTTPException(
            status_code=400,
            detail="Falta la dirección o ubicación de entrega",
        )

    lat, lng = body.delivery_location.lat, body.delivery_location.lng
    location_check = await validate_delivery_location(
        street=body.delivery_street,
        neighborhood=body.delivery_neighborhood,
        postal_code=body.delivery_postal_code,
        full_address=body.delivery_address,
        pin_lat=lat,
        pin_lng=lng,
        pin_confirmed=body.pin_confirmed,
    )
    if location_check.status in ("mismatch", "confirm"):
        raise HTTPException(status_code=400, detail=location_check.message)
    fee_lat, fee_lng = lat, lng
    if location_check.use_geocoded_for_fee and location_check.fee_lat is not None:
        fee_lat, fee_lng = location_check.fee_lat, location_check.fee_lng
    await ensure_coverage(db, fee_lat, fee_lng)

    try:
        priced = await _price(
            db,
            user,
            body,
            apply_points=True,
            lat=fee_lat,
            lng=fee_lng,
            config=config,
            check_open=True,
        )
        rows = priced["rows"]
        delivery_address = body.delivery_address
        delivery_location = f"SRID=4326;POINT({lng} {lat})"
        now = datetime.now(timezone.utc)
        primary_row = rows[0]
        primary_base_total = _money(
            max(
                primary_row["subtotal"]
                + primary_row["delivery_fee"]
                - primary_row["discount"]
                + primary_row["tip_amount"]
                + priced["service_fee"]
                + priced["guest_service_fee"]
                + priced["surcharge_total"]
                - priced["loyalty_discount"]
                - priced["referral_credit_preview"]
                - priced["membership_discount"],
                Decimal("0.00"),
            )
        )
        group = OrderGroup(
            user_id=user.id,
            status="pending",
            delivery_address=delivery_address,
            delivery_location=delivery_location,
            notes=body.notes,
            subtotal=priced["subtotal"],
            delivery_total=priced["delivery_total"],
            service_fee=priced["service_fee"],
            guest_service_fee=priced["guest_service_fee"],
            tip_amount=priced["tip_total"],
            loyalty_discount=priced["loyalty_discount"],
            referral_credit_amount=priced["referral_credit_preview"],
            membership_id=(
                priced["membership"].id if priced["membership"] else None
            ),
            membership_discount=priced["membership_discount"],
            surcharge_id=(
                priced["surcharge"].id if priced.get("surcharge") else None
            ),
            surcharge_label=(
                priced["surcharge"].label if priced.get("surcharge") else None
            ),
            surcharge_total=priced["surcharge_total"],
            surcharge_courier=priced["surcharge_courier"],
            surcharge_platform=priced["surcharge_platform"],
            total=priced["total"],
            payment_method=body.payment_method,
            payment_status="pending",
            placed_at=now,
        )
        db.add(group)
        await db.flush()

        created_orders: list[tuple[Order, dict]] = []
        for index, row in enumerate(rows):
            restaurant = row["restaurant"]
            is_primary = index == 0
            child_total = (
                primary_base_total
                if is_primary
                else _money(
                    max(
                        row["subtotal"]
                        + row["delivery_fee"]
                        - row["discount"]
                        + row["tip_amount"],
                        Decimal("0.00"),
                    )
                )
            )
            order = Order(
                user_id=user.id,
                restaurant_id=restaurant.id,
                parent_order_id=group.id,
                status="pending",
                prices_pending=row["has_open_price"],
                delivery_mode="platform",
                fulfillment_type="delivery",
                subtotal=row["subtotal"],
                delivery_fee=row["delivery_fee"],
                total=child_total,
                delivery_address=delivery_address,
                delivery_location=delivery_location,
                notes=body.notes,
                coupon_id=row["coupon"].id if row["coupon"] else None,
                coupon_code=(
                    row["coupon_code"].strip().upper()
                    if row["coupon_code"]
                    else None
                ),
                discount_amount=row["discount"],
                estimated_delivery_min=row["estimated_delivery_min"],
                payment_method=body.payment_method,
                payment_status="pending",
                platform_commission=row["platform_commission"],
                flat_usage_fee=(
                    priced["service_fee"] if is_primary else Decimal("0.00")
                ),
                guest_service_fee=(
                    priced["guest_service_fee"]
                    if is_primary
                    else Decimal("0.00")
                ),
                delivery_earnings=row["delivery_earnings"],
                delivery_distance_km=row["distance_km"],
                tip_amount=row["tip_amount"],
                points_redeemed=(
                    priced["points_redeemed"] if is_primary else 0
                ),
                loyalty_discount=(
                    priced["loyalty_discount"] if is_primary else Decimal("0.00")
                ),
                referral_credit_amount=Decimal("0.00"),
                restaurant_owes_platform=Decimal("0.00"),
                surcharge_id=(
                    priced["surcharge"].id
                    if is_primary and priced.get("surcharge")
                    else None
                ),
                surcharge_label=(
                    priced["surcharge"].label
                    if is_primary and priced.get("surcharge")
                    else None
                ),
                surcharge_total=(
                    priced["surcharge_total"]
                    if is_primary
                    else Decimal("0.00")
                ),
                surcharge_courier=(
                    priced["surcharge_courier"]
                    if is_primary
                    else Decimal("0.00")
                ),
                surcharge_platform=(
                    priced["surcharge_platform"]
                    if is_primary
                    else Decimal("0.00")
                ),
                placed_at=now,
            )
            db.add(order)
            await db.flush()
            created_orders.append((order, row))
            for entry in row["items_data"]:
                menu_item = entry["menu_item"]
                item = entry["item"]
                unit_price = entry["unit_price"]
                line_subtotal = unit_price * item.quantity
                order_item = OrderItem(
                    order_id=order.id,
                    menu_item_id=menu_item.id,
                    name=menu_item.name,
                    quantity=item.quantity,
                    unit_price=unit_price,
                    subtotal=line_subtotal,
                    price_pending=bool(menu_item.open_price),
                    open_price=bool(menu_item.open_price),
                    notes=item.notes,
                )
                db.add(order_item)
                await db.flush()
                for selected in entry["options"]:
                    db.add(
                        OrderItemOption(
                            order_item_id=order_item.id,
                            option_id=selected["option_id"],
                            group_name=selected["group_name"],
                            name=selected["name"],
                            price_delta=selected["price_delta"],
                            portion=selected.get("portion", 1),
                        )
                    )
            await reserve_for_order(db, restaurant, row["items_data"], order.id)
            if row["coupon"]:
                coupon = row["coupon"]
                coupon.current_uses = int(coupon.current_uses or 0) + 1
                await record_redemption(
                    db, coupon, user.id, order.id, row["discount"]
                )

        primary_order = created_orders[0][0]
        actual_membership = await membership_service.apply_delivery(
            db,
            user,
            primary_order,
            priced["subtotal"],
            config["base_fee"],
            float(priced["max_distance"])
            if priced["max_distance"] is not None
            else None,
            platform_delivery=True,
        )
        actual_membership = _money(actual_membership)
        primary_order.membership_discount = actual_membership
        group.membership_discount = actual_membership
        group.membership_id = (
            primary_order.membership_id if actual_membership > 0 else None
        )

        actual_referral = _money(
            await apply_credit(
                db,
                user,
                primary_order,
                cap=priced["total_after_loyalty"],
            )
        )
        primary_order.referral_credit_amount = actual_referral
        group.referral_credit_amount = actual_referral

        final_total = max(
            _money(priced["subtotal"])
            - _money(priced["discount_total"])
            + _money(priced["delivery_total"])
            + _money(priced["service_fee"])
            + _money(priced["guest_service_fee"])
            + _money(priced["tip_total"])
            + _money(priced["surcharge_total"])
            - _money(priced["loyalty_discount"])
            - actual_referral
            - actual_membership,
            Decimal("0.00"),
        )
        group.total = _money(final_total)
        primary_order.total = _money(
            max(
                priced["rows"][0]["subtotal"]
                + priced["rows"][0]["delivery_fee"]
                - priced["rows"][0]["discount"]
                + priced["rows"][0]["tip_amount"]
                + priced["service_fee"]
                + priced["guest_service_fee"]
                + priced["surcharge_total"]
                - priced["loyalty_discount"]
                - actual_referral
                - actual_membership,
                Decimal("0.00"),
            )
        )
        if getattr(body, "cart_token", None):
            from app.services import cart_service

            await cart_service.delete_anonymous_cart(db, body.cart_token)
        await db.commit()
        await db.refresh(group)
        result = await _serialize_group(db, group)
        result["placed_at"] = group.placed_at.isoformat() if group.placed_at else None
        result["points_redeemed"] = priced["points_redeemed"]

        from app.services.beka_service import schedule_beka_order_webhook
        from app.services.push_service import (
            schedule_new_order,
            schedule_order_status,
        )

        for order, _row in created_orders:
            if body.payment_method == "cash":
                schedule_new_order(str(order.id))
                schedule_order_status(str(order.id), "pending")
            else:
                schedule_beka_order_webhook(str(order.id))
        return result
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        logger.exception("No se pudo crear el pedido multinegocio")
        raise


def derive_group_status(orders: list[Order]) -> str:
    if not orders:
        return "pending"
    active = [o for o in orders if o.status != "cancelled"]
    if not active:
        return "cancelled"
    if all(o.status == "delivered" for o in active):
        return "delivered"
    if all(o.status in ("delivered", "delivery_failed") for o in active):
        return "delivery_failed"
    if any(o.status in ("picked_up", "in_delivery") for o in active):
        return "in_delivery"
    if all(o.status == "ready" for o in active):
        return "ready"
    if any(o.status == "preparing" for o in active):
        return "preparing"
    if any(o.status == "confirmed" for o in active):
        return "confirmed"
    return "pending"


async def sync_group_status(db: AsyncSession, group_id):
    group = await db.get(OrderGroup, group_id)
    if not group:
        return None
    orders = list(
        (
            await db.execute(
                select(Order).where(Order.parent_order_id == group_id)
            )
        ).scalars().all()
    )
    group.status = derive_group_status(orders)
    await db.flush()
    return group


async def list_multi_orders(db: AsyncSession, user: User) -> dict:
    query = select(OrderGroup).order_by(OrderGroup.placed_at.desc()).limit(100)
    if not user.is_superuser:
        query = query.where(OrderGroup.user_id == user.id)
    groups = (await db.execute(query)).scalars().all()
    items = []
    for group in groups:
        items.append(await _serialize_group(db, group))
    return {"groups": items}


async def get_multi_order(
    db: AsyncSession, user: User, group_id: uuid.UUID | str
) -> dict:
    group = await db.scalar(
        select(OrderGroup)
        .where(OrderGroup.id == _parse_uuid(group_id, "Pedido inválido"))
        .options(selectinload(OrderGroup.orders))
    )
    if not group or (not user.is_superuser and group.user_id != user.id):
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    return await _serialize_group(db, group)


async def switch_group_to_cash(
    db: AsyncSession, user: User, group_id: uuid.UUID | str
) -> dict:
    group = await db.scalar(
        select(OrderGroup)
        .where(OrderGroup.id == _parse_uuid(group_id, "Pedido inválido"))
        .options(selectinload(OrderGroup.orders))
    )
    if not group or (not user.is_superuser and group.user_id != user.id):
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if group.payment_method != "transfer":
        raise HTTPException(status_code=400, detail="Este pedido no es por transferencia")
    if group.payment_status == "approved":
        raise HTTPException(
            status_code=400,
            detail="El pago ya está confirmado; no se puede cambiar a efectivo.",
        )
    if group.status != "pending":
        raise HTTPException(status_code=400, detail="El pedido ya no se puede modificar.")
    group.payment_method = "cash"
    group.payment_status = "pending"
    group.cep_status = None
    group.transfer_tracking_key = None
    group.cep_validated_at = None
    group.cep_sender_bank = None
    group.cep_receiver_bank = None
    group.cep_payload = None
    orders = list(group.orders)
    for order in orders:
        order.payment_method = "cash"
        order.payment_status = "pending"
    await db.commit()
    await db.refresh(group)
    result = await _serialize_group(db, group)
    from app.services.push_service import schedule_new_order, schedule_order_status

    for order in orders:
        schedule_new_order(str(order.id))
        schedule_order_status(str(order.id), "pending")
    return result
