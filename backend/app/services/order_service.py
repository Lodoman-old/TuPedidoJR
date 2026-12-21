import logging
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.coupon import Coupon
from app.models.restaurant import Restaurant
from app.services.coupon_service import evaluate_coupon
from app.services.rounding import round_half_down
from app.services.setting_service import get_setting

logger = logging.getLogger(__name__)


async def get_setting_value(db: AsyncSession, key: str, default: str) -> str:
    value = await get_setting(db, key, None)
    return default if value is None else value


async def get_approval_timeout_min(db: AsyncSession) -> int:
    raw = await get_setting_value(db, "DELIVERY_APPROVAL_TIMEOUT_MIN", "30")
    try:
        return max(int(float(raw)), 0)
    except (TypeError, ValueError):
        return 30


async def get_int_setting(db: AsyncSession, key: str, default: int) -> int:
    raw = await get_setting_value(db, key, str(default))
    try:
        return max(int(float(raw)), 0)
    except (TypeError, ValueError):
        return default


async def delivery_ops_v2_enabled(db: AsyncSession) -> bool:
    value = await get_setting_value(db, "DELIVERY_OPS_V2_ENABLED", "false")
    return str(value).strip().lower() == "true"


async def resolve_item_options(db: AsyncSession, menu_item, option_ids: list[str] | None):
    """Validate selected options and return (unit_price, selected_options)."""
    from decimal import Decimal
    from app.models.menu_option import MenuOptionGroup

    groups = list(menu_item.option_groups or [])
    selected = []
    by_group: dict = {}
    option_lookup = {
        str(option.id): (group, option)
        for group in groups
        for option in (group.options or [])
    }

    for option_id in option_ids or []:
        found = option_lookup.get(str(option_id))
        if not found:
            raise ValueError("Una opción seleccionada no pertenece a este platillo")
        group, option = found
        if not option.is_available:
            raise ValueError(f"La opción '{option.name}' no está disponible")
        by_group.setdefault(str(group.id), []).append(option)

    for group in groups:
        chosen = by_group.get(str(group.id), [])
        if group.is_required and len(chosen) < max(group.min_selections, 1):
            raise ValueError(f"Debes elegir una opción en '{group.name}'")
        if len(chosen) < group.min_selections:
            raise ValueError(
                f"Elige al menos {group.min_selections} opción(es) en '{group.name}'"
            )
        if len(chosen) > group.max_selections:
            raise ValueError(
                f"Elige máximo {group.max_selections} opción(es) en '{group.name}'"
            )
        if group.selection_type == "single" and len(chosen) > 1:
            raise ValueError(f"Solo puedes elegir una opción en '{group.name}'")
        if (
            group.selection_type == "multiple"
            and len(chosen) == 1
            and not chosen[0].can_be_alone
        ):
            raise ValueError(
                f"'{chosen[0].name}' no puede pedirse solo en '{group.name}'. "
                "Elige al menos dos opciones."
            )

    unit_price = Decimal(menu_item.price or 0)
    replace_price = None
    for group in groups:
        chosen = by_group.get(str(group.id), [])
        if group.pricing_mode != "replace" or not chosen:
            continue
        price = max(Decimal(option.price_delta or 0) for option in chosen)
        replace_price = price if replace_price is None else max(replace_price, price)
    if replace_price is not None:
        unit_price = replace_price

    selected = []
    for group in groups:
        chosen = by_group.get(str(group.id), [])
        if not chosen:
            continue
        is_max = group.pricing_mode == "max"
        is_replace = group.pricing_mode == "replace"
        portion = (Decimal("1") / Decimal(len(chosen))) if is_max else Decimal("1")
        if is_max:
            unit_price = max(
                unit_price,
                max(Decimal(option.price_delta or 0) for option in chosen),
            )
        elif not is_replace:
            unit_price += sum(
                (Decimal(option.price_delta or 0) for option in chosen),
                Decimal("0"),
            )
        for option in chosen:
            selected.append({
                "option_id": str(option.id),
                "group_name": group.name,
                "name": option.name,
                "price_delta": (
                    Decimal("0") if is_replace
                    else Decimal(option.price_delta or 0)
                ),
                "portion": portion,
            })
    if getattr(menu_item, "open_price", False):
        unit_price = Decimal("0")
    elif unit_price <= 0:
        raise ValueError("Este producto no tiene un precio configurado")
    return unit_price, selected






async def get_commission_rate(db: AsyncSession, restaurant: Restaurant) -> Decimal:
    """El porcentaje por platillo ya no se usa: el cobro es una cuota fija."""
    return Decimal("0")


def apply_commission(price: Decimal, rate: Decimal) -> Decimal:
    """Customer-facing price with the platform commission included."""
    base = Decimal(price or 0)
    if rate <= 0:
        return base.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return (base * (Decimal("1") + rate / Decimal("100"))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    )


async def calculate_order_totals(
    db: AsyncSession,
    restaurant: Restaurant,
    items_data: list,
    coupon_code: str | None = None,
    delivery_lat: float = None,
    delivery_lng: float = None,
    tip_amount: Decimal = Decimal("0"),
    loyalty_discount: Decimal = Decimal("0"),
    pickup: bool = False,
    is_guest: bool = False,
    user_id=None,
    apply_surcharge: bool = True,
) -> tuple:
    rate = Decimal("0")
    base_subtotal = Decimal("0.00")
    subtotal = Decimal("0.00")
    for entry in items_data:
        base_price = Decimal(entry["unit_price"] or 0)
        marked_price = base_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        entry["base_unit_price"] = base_price
        entry["unit_price"] = marked_price
        base_subtotal += base_price * entry["item"].quantity
        subtotal += marked_price * entry["item"].quantity

    # Los cálculos del pedido se muestran y cobran sin decimales.
    subtotal = round_half_down(subtotal)

    base_fee = Decimal(await get_setting_value(db, "DELIVERY_BASE_FEE", "25.0"))
    delivery_fee = base_fee
    distance_km = None
    own_delivery = restaurant.delivery_mode == "own"
    if pickup:
        delivery_fee = Decimal("0")
    elif own_delivery:
        delivery_fee = Decimal(restaurant.delivery_fee or 0)
    elif delivery_lat is not None and delivery_lng is not None:
        try:
            result = await db.execute(
                text("""
                    SELECT
                        ST_Y(r.location::geometry) AS lat,
                        ST_X(r.location::geometry) AS lng
                    FROM restaurants r WHERE r.id = :rid
                """),
                {"rid": restaurant.id},
            )
            row = result.mappings().first()
            if row and row["lat"] is not None and row["lng"] is not None:
                from app.services.route_service import route_distance_km
                distance_km, _source = await route_distance_km(
                    db,
                    float(row["lat"]),
                    float(row["lng"]),
                    delivery_lat,
                    delivery_lng,
                )
        except Exception as exc:
            logger.warning("No se pudo calcular la distancia, usando tarifa base: %s", exc)

        if distance_km is not None:
            free_radius_str = await get_setting_value(db, "DELIVERY_FREE_RADIUS_KM", "6.0")
            extra_per_km_str = await get_setting_value(db, "DELIVERY_EXTRA_FEE_PER_KM", "5.0")
            free_radius = float(free_radius_str)
            extra_per_km = Decimal(extra_per_km_str)
            if distance_km <= free_radius:
                delivery_fee = base_fee
            else:
                extra_km = Decimal(str(distance_km - free_radius))
                delivery_fee = base_fee + (extra_km * extra_per_km)

    delivery_fee = round_half_down(delivery_fee)

    surcharge = None
    surcharge_total = Decimal("0.00")
    surcharge_courier = Decimal("0.00")
    surcharge_platform = Decimal("0.00")
    if apply_surcharge and not pickup and not own_delivery:
        from app.services.delivery_surcharge_service import get_active_surcharge

        surcharge = await get_active_surcharge(db)
        if surcharge:
            surcharge_total = round_half_down(
                Decimal(str(surcharge.amount or 0))
            )
            surcharge_courier = round_half_down(
                Decimal(str(surcharge.courier_amount or 0))
            )
            surcharge_platform = round_half_down(
                Decimal(str(surcharge.platform_amount or 0))
            )

    fee_raw = restaurant.fixed_fee
    if fee_raw is None:
        fee_raw = await get_setting_value(db, "APP_FIXED_RESTAURANT_FEE", "5.0")
    try:
        platform_commission = Decimal(str(fee_raw or 0))
    except Exception:
        platform_commission = Decimal("0.00")
    platform_commission = max(
        Decimal("0.00"),
        min(platform_commission, subtotal),
    )
    platform_commission = round_half_down(platform_commission)

    flat_fee_str = await get_setting_value(db, "APP_FLAT_USAGE_FEE", "5.0")
    flat_usage_fee = round_half_down(Decimal(flat_fee_str))
    guest_extra = Decimal("0.00")
    if is_guest:
        guest_fee_str = await get_setting_value(
            db, "APP_GUEST_SERVICE_FEE", "1.0"
        )
        try:
            guest_extra = round_half_down(Decimal(guest_fee_str))
        except Exception:
            guest_extra = Decimal("1.00")
        guest_extra = max(Decimal("0.00"), guest_extra)
        flat_usage_fee = round_half_down(flat_usage_fee + guest_extra)

    discount = Decimal("0.00")
    coupon = None
    coupon_error = None
    if coupon_code:
        coupon, discount, coupon_error = await evaluate_coupon(
            db, coupon_code, restaurant.id, subtotal, user_id=user_id
        )
        if coupon_error:
            coupon = None
            discount = Decimal("0.00")

    tip = round_half_down(Decimal(tip_amount or 0))
    loyalty = round_half_down(Decimal(loyalty_discount or 0))
    delivery_earnings = (
        Decimal("0") if own_delivery or pickup
        else round_half_down(delivery_fee + tip + surcharge_courier)
    )
    total = round_half_down(
        subtotal
        + delivery_fee
        + flat_usage_fee
        - discount
        - loyalty
        + tip
        + surcharge_total
    )
    if total < 0:
        total = Decimal("0.00")

    return (
        subtotal,
        delivery_fee,
        discount,
        total,
        coupon,
        platform_commission,
        flat_usage_fee,
        delivery_earnings,
        distance_km,
        coupon_error,
        guest_extra,
        surcharge,
        surcharge_total,
        surcharge_courier,
        surcharge_platform,
    )
