"""Servicio de alojamiento: hoteles, casas, cabañas y departamentos.

Reutiliza el motor de rentas para reservas, anticipos, cupones y
comprobantes, pero trabaja con estancias por noches y unidades con
capacidad de huéspedes.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.business_service import BusinessService
from app.models.lodging_extra import LodgingExtra
from app.models.lodging_rate import LodgingRate
from app.models.lodging_review import LodgingReview
from app.models.rental_booking import RentalBooking, RentalBookingExtra, RentalBookingItem
from app.models.restaurant import Restaurant
from app.schemas.lodging import (
    LodgingAvailabilityOut,
    LodgingAvailabilityUnit,
    LodgingBookingOut,
    LodgingNightRate,
    LodgingSearchItem,
    LodgingUnitOut,
)
from app.services.appointment_payment_service import payment_plan
from app.services.coupon_service import evaluate_coupon
from app.services.order_service import get_setting_value
from app.services.push_service import schedule_new_rental
from app.services.rental_payment_service import schedule_rental_validation

LOCAL_TZ = ZoneInfo("America/Mexico_City")
ACTIVE_STATUSES = ("pending", "confirmed", "checked_in")
LODGING_TYPES = ("hotel", "house", "cabin", "apartment", "room")
LODGING_TYPE_LABELS = {
    "hotel": "Hotel",
    "house": "Casa",
    "cabin": "Cabaña",
    "apartment": "Departamento",
    "room": "Habitación",
}


def today_local() -> date:
    return datetime.now(LOCAL_TZ).date()


def parse_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def nights_between(check_in: date, check_out: date) -> int:
    return max(0, (check_out - check_in).days)


def local_dt(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=LOCAL_TZ)


def to_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def amenities_list(value: str | None) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def amenities_text(value: list[str] | None) -> str | None:
    items = [str(item).strip()[:80] for item in (value or []) if str(item).strip()]
    return ", ".join(dict.fromkeys(items))[:2000] or None


def zone_slug(value: str | None) -> str:
    """Convierte una colonia o comunidad en un slug para URL y SEO."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text or "zona"


async def lodging_zone_summaries(db: AsyncSession) -> list[dict]:
    """Colonias y comunidades con alojamiento activo, con conteo."""
    rows = (await db.execute(
        select(Restaurant.neighborhood, func.count(Restaurant.id))
        .where(
            Restaurant.business_type == "lodging",
            Restaurant.status == "active",
            Restaurant.public_page_enabled.is_(True),
            Restaurant.neighborhood.is_not(None),
            Restaurant.neighborhood != "",
            or_(
                Restaurant.affiliation_expires_at.is_(None),
                Restaurant.affiliation_expires_at >= today_local(),
            ),
        )
        .group_by(Restaurant.neighborhood)
        .order_by(func.count(Restaurant.id).desc(), Restaurant.neighborhood)
    )).all()
    return [
        {"name": name, "slug": zone_slug(name), "count": int(count)}
        for name, count in rows
        if name
    ]


def unit_out(unit: BusinessService) -> LodgingUnitOut:
    return LodgingUnitOut(
        id=unit.id,
        restaurant_id=unit.restaurant_id,
        name=unit.name,
        description=unit.description,
        price=unit.price,
        stock=int(unit.stock or 1),
        capacity_adults=int(unit.capacity_adults or 1),
        capacity_children=int(unit.capacity_children or 0),
        bedrooms=int(unit.bedrooms or 0),
        bathrooms=int(unit.bathrooms or 0),
        beds=int(unit.beds or 1),
        amenities=amenities_list(unit.amenities),
        min_nights=int(unit.min_nights or 1),
        check_in_time=unit.check_in_time or time(15, 0),
        check_out_time=unit.check_out_time or time(12, 0),
        cleaning_fee=unit.cleaning_fee or Decimal("0"),
        security_deposit=unit.security_deposit or Decimal("0"),
        weekend_price=unit.weekend_price,
        image_url=unit.image_url,
        is_active=bool(unit.is_active),
        sort_order=int(unit.sort_order or 0),
    )


def property_coords(restaurant: Restaurant) -> tuple[float | None, float | None]:
    try:
        from shapely import wkb

        if restaurant.location is None:
            return None, None
        point = wkb.loads(bytes(restaurant.location.data))
        return float(point.y), float(point.x)
    except Exception:
        return None, None


def booking_out(
    booking: RentalBooking,
    restaurant_name: str | None = None,
    review: LodgingReview | None = None,
) -> LodgingBookingOut:
    return LodgingBookingOut(
        id=booking.id,
        restaurant_id=booking.restaurant_id,
        restaurant_name=restaurant_name,
        client_name=booking.client_name,
        client_phone=booking.client_phone,
        start_at=booking.start_at,
        end_at=booking.end_at,
        status=booking.status,
        booking_kind=booking.booking_kind or "lodging",
        is_block=bool(booking.is_block),
        adults=int(booking.adults or 1),
        children=int(booking.children or 0),
        payment_mode=booking.payment_mode,
        payment_method=booking.payment_method or "cash",
        payment_status=booking.payment_status,
        deposit_amount=booking.deposit_amount or Decimal("0"),
        deposit_percent=booking.deposit_percent or Decimal("0"),
        online_amount=booking.online_amount or Decimal("0"),
        cash_due=booking.cash_due or Decimal("0"),
        business_credit=booking.business_credit or Decimal("0"),
        business_debt=booking.business_debt or Decimal("0"),
        platform_fee=booking.platform_fee or Decimal("0"),
        business_fee=booking.business_fee or Decimal("0"),
        coupon_code=booking.coupon_code,
        discount_amount=booking.discount_amount or Decimal("0"),
        proof_url=booking.proof_url,
        receipt_status=booking.receipt_status,
        notes=booking.notes,
        arrival_time=booking.arrival_time,
        items=[
            {
                "id": item.id,
                "unit_id": item.service_id,
                "name": item.name,
                "quantity": item.quantity,
                "unit_price": item.unit_price,
                "nights": max(1, int(item.duration_min or 1440) // 1440),
                "start_at": item.start_at,
                "end_at": item.end_at,
                "subtotal": item.subtotal,
            }
            for item in sorted(booking.items, key=lambda row: row.start_at)
        ],
        extras=[
            {
                "id": extra.id,
                "extra_id": extra.extra_id,
                "name": extra.name,
                "price": extra.price,
                "charge_type": extra.charge_type,
                "quantity": extra.quantity,
                "subtotal": extra.subtotal,
            }
            for extra in booking.extras
        ],
        refund_amount=booking.refund_amount or Decimal("0"),
        review_rating=int(review.rating) if review else None,
        review_comment=review.comment if review else None,
    )


def reviewer_name(value: str | None) -> str:
    """Muestra el nombre del huésped sin exponer el apellido completo."""
    parts = str(value or "").strip().split()
    if not parts:
        return "Huésped"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


async def lodging_review_rows(
    db: AsyncSession,
    restaurant_id,
    limit: int = 30,
) -> list[dict]:
    rows = (await db.execute(
        select(LodgingReview, RentalBooking)
        .join(RentalBooking, RentalBooking.id == LodgingReview.booking_id)
        .where(LodgingReview.restaurant_id == restaurant_id)
        .order_by(LodgingReview.created_at.desc())
        .limit(limit)
    )).all()
    result = []
    for review, booking in rows:
        unit_name = booking.items[0].name if booking.items else None
        result.append({
            "id": review.id,
            "rating": int(review.rating),
            "comment": review.comment,
            "photos": list(review.photos or []),
            "reply": review.reply,
            "replied_at": review.replied_at,
            "attended_at": review.attended_at,
            "author": reviewer_name(booking.client_name),
            "unit_name": unit_name,
            "created_at": review.created_at,
        })
    return result


async def active_units(
    db: AsyncSession,
    restaurant_id,
    *,
    include_inactive: bool = False,
) -> list[BusinessService]:
    query = select(BusinessService).where(
        BusinessService.restaurant_id == restaurant_id,
        BusinessService.is_rental.is_(True),
    )
    if not include_inactive:
        query = query.where(BusinessService.is_active.is_(True))
    query = query.order_by(BusinessService.sort_order, BusinessService.name)
    return list((await db.execute(query)).scalars().all())


async def unit_available_quantity(
    db: AsyncSession,
    unit: BusinessService,
    check_in: date,
    check_out: date,
) -> int:
    nights = nights_between(check_in, check_out)
    stock = int(unit.stock or 0)
    if nights <= 0 or stock <= 0:
        return 0

    start_utc = to_utc(local_dt(check_in, time(0, 0)))
    end_utc = to_utc(local_dt(check_out, time(0, 0)))
    items = list((await db.execute(
        select(RentalBookingItem)
        .join(RentalBooking, RentalBooking.id == RentalBookingItem.booking_id)
        .where(
            RentalBookingItem.service_id == unit.id,
            RentalBooking.status.in_(ACTIVE_STATUSES),
            RentalBookingItem.start_at < end_utc,
            RentalBookingItem.end_at > start_utc,
        )
    )).scalars().all())

    max_used = 0
    day = check_in
    while day < check_out:
        night_start = to_utc(local_dt(day, time(0, 0)))
        night_end = to_utc(local_dt(day + timedelta(days=1), time(0, 0)))
        used = sum(
            int(item.quantity or 0)
            for item in items
            if item.start_at < night_end and item.end_at > night_start
        )
        max_used = max(max_used, used)
        day += timedelta(days=1)
    return max(0, stock - max_used)


async def rates_for_unit(
    db: AsyncSession,
    unit_id,
    check_in: date,
    check_out: date,
) -> list[LodgingRate]:
    if check_out <= check_in:
        return []
    return list((await db.execute(
        select(LodgingRate).where(
            LodgingRate.unit_id == unit_id,
            LodgingRate.start_date < check_out,
            LodgingRate.end_date >= check_in,
        ).order_by(LodgingRate.start_date)
    )).scalars().all())


def build_nightly_breakdown(
    unit: BusinessService,
    rates: list[LodgingRate],
    check_in: date,
    check_out: date,
) -> list[LodgingNightRate]:
    result: list[LodgingNightRate] = []
    day = check_in
    while day < check_out:
        matching = [
            rate for rate in rates
            if rate.start_date <= day <= rate.end_date
        ]
        matching.sort(key=lambda rate: ((rate.end_date - rate.start_date).days, rate.start_date))
        rate = matching[0] if matching else None
        if rate is not None:
            price = rate.price_per_night
            label = rate.name
        elif unit.weekend_price is not None and day.weekday() in (4, 5):
            price = unit.weekend_price
            label = "Fin de semana"
        else:
            price = unit.price
            label = None
        result.append(LodgingNightRate(
            date=day,
            price=price or Decimal("0"),
            label=label,
        ))
        day += timedelta(days=1)
    return result


def effective_min_nights(
    unit: BusinessService,
    rates: list[LodgingRate],
    check_in: date,
    check_out: date,
) -> int:
    minimum = max(1, int(unit.min_nights or 1))
    for rate in rates:
        if rate.start_date < check_out and rate.end_date >= check_in and rate.min_nights:
            minimum = max(minimum, int(rate.min_nights))
    return minimum


async def unit_stay_prices(
    db: AsyncSession,
    unit: BusinessService,
    check_in: date,
    check_out: date,
) -> tuple[Decimal, Decimal, Decimal, list[LodgingNightRate], Decimal, int]:
    rates = await rates_for_unit(db, unit.id, check_in, check_out)
    breakdown = build_nightly_breakdown(unit, rates, check_in, check_out)
    nights = max(0, len(breakdown))
    nightly_total = sum((row.price for row in breakdown), Decimal("0"))
    cleaning = unit.cleaning_fee or Decimal("0")
    average = (nightly_total / nights).quantize(Decimal("0.01")) if nights else Decimal("0")
    minimum = effective_min_nights(unit, rates, check_in, check_out)
    return nightly_total, cleaning, nightly_total + cleaning, breakdown, average, minimum


async def property_units_availability(
    db: AsyncSession,
    restaurant_id,
    *,
    check_in: date | None = None,
    check_out: date | None = None,
    guests: int | None = None,
) -> tuple[list[BusinessService], list[LodgingAvailabilityUnit]]:
    units = await active_units(db, restaurant_id)
    if guests:
        units = [
            unit for unit in units
            if int(unit.capacity_adults or 0) + int(unit.capacity_children or 0) >= guests
        ]
    if not check_in or not check_out:
        return units, []

    nights = nights_between(check_in, check_out)
    results: list[LodgingAvailabilityUnit] = []
    for unit in units:
        nightly_total, cleaning, subtotal, breakdown, average, minimum = await unit_stay_prices(
            db, unit, check_in, check_out
        )
        if nights < minimum:
            continue
        available_qty = await unit_available_quantity(db, unit, check_in, check_out)
        results.append(LodgingAvailabilityUnit(
            unit=unit_out(unit),
            available=available_qty > 0,
            available_quantity=available_qty,
            nights=nights,
            nightly_total=nightly_total,
            cleaning_fee=cleaning,
            subtotal=subtotal,
            security_deposit=unit.security_deposit or Decimal("0"),
            average_nightly=average,
            nightly_breakdown=breakdown,
        ))
    return units, results


def _property_item(
    restaurant: Restaurant,
    units: list[BusinessService],
    availability: list[LodgingAvailabilityUnit],
) -> LodgingSearchItem:
    coords = property_coords(restaurant)
    price_from = min((unit.price or Decimal("0") for unit in units), default=Decimal("0"))
    amenities: list[str] = []
    for unit in units:
        for item in amenities_list(unit.amenities):
            if item not in amenities:
                amenities.append(item)
    stay_total = None
    if availability:
        stay_total = min(
            (row.subtotal for row in availability if row.available),
            default=None,
        )
    return LodgingSearchItem(
        id=restaurant.id,
        name=restaurant.name,
        description=restaurant.description,
        slug=restaurant.slug,
        lodging_type=restaurant.lodging_type or "hotel",
        neighborhood=restaurant.neighborhood,
        landmark=restaurant.landmark,
        address=restaurant.address,
        phone=restaurant.phone,
        logo_url=restaurant.logo_url,
        rating=restaurant.rating or Decimal("0"),
        latitude=coords[0],
        longitude=coords[1],
        amenities=amenities[:20],
        units_count=len(units),
        price_from=price_from,
        available_units=len([row for row in availability if row.available]) if availability else None,
        stay_total=stay_total,
    )


async def search_lodging(
    db: AsyncSession,
    *,
    q: str | None = None,
    zone: str | None = None,
    lodging_type: str | None = None,
    guests: int | None = None,
    check_in: date | None = None,
    check_out: date | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    amenities: list[str] | None = None,
    sort: str = "recommended",
    limit: int = 100,
) -> list[LodgingSearchItem]:
    query = select(Restaurant).where(
        Restaurant.business_type == "lodging",
        Restaurant.status == "active",
        Restaurant.public_page_enabled.is_(True),
        Restaurant.affiliation_expires_at.is_not(None),
        Restaurant.affiliation_expires_at >= today_local(),
    )
    if lodging_type:
        query = query.where(Restaurant.lodging_type == lodging_type)
    if zone:
        like = f"%{zone.strip()}%"
        query = query.where(or_(
            Restaurant.neighborhood.ilike(like),
            Restaurant.landmark.ilike(like),
            Restaurant.name.ilike(like),
        ))
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(
            Restaurant.name.ilike(like),
            Restaurant.description.ilike(like),
            Restaurant.neighborhood.ilike(like),
            Restaurant.landmark.ilike(like),
            Restaurant.cuisine.ilike(like),
        ))
    query = query.order_by(Restaurant.rating.desc(), Restaurant.name)
    restaurants = list((await db.execute(query)).scalars().all())

    results: list[LodgingSearchItem] = []
    wanted_amenities = [item.casefold() for item in (amenities or []) if item.strip()]
    for restaurant in restaurants:
        units, availability = await property_units_availability(
            db,
            restaurant.id,
            check_in=check_in,
            check_out=check_out,
            guests=guests,
        )
        if not units:
            continue
        if check_in and check_out and not any(row.available for row in availability):
            continue
        item = _property_item(restaurant, units, availability)
        if min_price is not None and item.price_from < min_price:
            continue
        if max_price is not None and item.price_from > max_price:
            continue
        if wanted_amenities:
            available_amenities = {value.casefold() for value in item.amenities}
            if not all(value in available_amenities for value in wanted_amenities):
                continue
        results.append(item)

    if sort == "price":
        results.sort(key=lambda row: row.price_from)
    elif sort == "rating":
        results.sort(key=lambda row: row.rating, reverse=True)
    elif sort == "name":
        results.sort(key=lambda row: row.name.casefold())
    else:
        results.sort(key=lambda row: (-float(row.rating or 0), row.name.casefold()))
    return results[:limit]


async def lodging_detail(
    db: AsyncSession,
    restaurant_id: str,
    *,
    check_in: date | None = None,
    check_out: date | None = None,
    guests: int | None = None,
) -> dict | None:
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant or restaurant.business_type != "lodging":
        return None
    units, availability = await property_units_availability(
        db,
        restaurant.id,
        check_in=check_in,
        check_out=check_out,
        guests=guests,
    )
    item = _property_item(restaurant, units, availability)
    extras = list((await db.execute(
        select(LodgingExtra).where(
            LodgingExtra.restaurant_id == restaurant.id,
            LodgingExtra.is_active.is_(True),
        ).order_by(LodgingExtra.sort_order, LodgingExtra.name)
    )).scalars().all())
    review_count, review_avg = (await db.execute(
        select(func.count(LodgingReview.id), func.avg(LodgingReview.rating)).where(
            LodgingReview.restaurant_id == restaurant.id
        )
    )).one()
    reviews = await lodging_review_rows(db, restaurant.id)
    return {
        "property": item.model_dump(),
        "amenities": item.amenities,
        "units": [unit_out(unit).model_dump() for unit in units],
        "availability": [row.model_dump() for row in availability],
        "reviews": reviews,
        "review_summary": {
            "count": int(review_count or 0),
            "average": round(float(review_avg or 0), 1),
        },
        "extras": [
            {
                "id": extra.id,
                "unit_id": extra.unit_id,
                "name": extra.name,
                "description": extra.description,
                "price": extra.price,
                "charge_type": extra.charge_type,
            }
            for extra in extras
        ],
        "fees": {
            "client_fee": str(await get_setting_value(db, "LODGING_CLIENT_FEE", "10.0")),
            "business_fee": str(await get_setting_value(db, "LODGING_BUSINESS_FEE", "5.0")),
            "deposit_percent": str(await get_setting_value(db, "LODGING_DEPOSIT_PERCENT", "20")),
        },
        "policy": {
            "cancellation": (
                "Cancelación gratuita hasta 24 horas antes de la llegada. "
                "Entre 24 y 12 horas se reembolsa el 50% del anticipo. "
                "Menos de 12 horas o no-show no hay reembolso."
            ),
            "check_in": "La hora de llegada se confirma con el negocio.",
            "taxes": "Precios con impuestos incluidos.",
        },
    }


async def availability_for(
    db: AsyncSession,
    restaurant_id: str,
    *,
    check_in: date,
    check_out: date,
    guests: int,
) -> tuple[LodgingAvailabilityOut, Restaurant]:
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant or restaurant.business_type != "lodging":
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Alojamiento no encontrado")
    nights = nights_between(check_in, check_out)
    if nights <= 0:
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="La salida debe ser después de la llegada")
    _, availability = await property_units_availability(
        db,
        restaurant.id,
        check_in=check_in,
        check_out=check_out,
        guests=guests,
    )
    return LodgingAvailabilityOut(
        restaurant_id=restaurant.id,
        check_in=check_in,
        check_out=check_out,
        nights=nights,
        guests=guests,
        units=availability,
    ), restaurant


async def create_lodging_booking(
    db: AsyncSession,
    restaurant_id: str,
    body,
    current_user,
) -> LodgingBookingOut:
    from fastapi import HTTPException

    if current_user.is_guest and not current_user.phone_verified:
        raise HTTPException(
            status_code=403,
            detail="Confirma tu teléfono por WhatsApp antes de reservar.",
        )
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant or restaurant.business_type != "lodging":
        raise HTTPException(status_code=404, detail="Alojamiento no encontrado")
    if not body.accept_terms:
        raise HTTPException(status_code=400, detail="Acepta la política de cancelación")

    unit = await db.get(BusinessService, body.unit_id)
    if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
        raise HTTPException(status_code=404, detail="Habitación o unidad no encontrada")
    if not unit.is_active:
        raise HTTPException(status_code=400, detail="Esa unidad no está disponible")

    nights = nights_between(body.check_in, body.check_out)
    if nights <= 0:
        raise HTTPException(status_code=400, detail="La salida debe ser después de la llegada")
    if body.check_in < today_local():
        raise HTTPException(status_code=400, detail="La fecha de llegada ya pasó")
    if nights < int(unit.min_nights or 1):
        raise HTTPException(
            status_code=400,
            detail=f"La estancia mínima es de {unit.min_nights or 1} noche(s)",
        )
    # La tarifa puede tener un mínimo de noches distinto al de la unidad.
    _, _, _, _, _, minimum = await unit_stay_prices(db, unit, body.check_in, body.check_out)
    if nights < minimum:
        raise HTTPException(
            status_code=400,
            detail=f"La estancia mínima para esas fechas es de {minimum} noche(s)",
        )
    capacity = int(unit.capacity_adults or 0) + int(unit.capacity_children or 0)
    if body.adults + body.children > capacity:
        raise HTTPException(
            status_code=400,
            detail=f"La unidad admite hasta {capacity} huéspedes",
        )
    if body.quantity > int(unit.stock or 0):
        raise HTTPException(status_code=400, detail="No hay suficientes unidades disponibles")
    if body.payment_method == "cash" and body.payment_mode != "cash":
        raise HTTPException(
            status_code=400,
            detail="El pago en efectivo se realiza al llegar; elige pago completo en efectivo",
        )
    if body.payment_method == "transfer" and body.payment_mode != "cash" and not (body.proof_url or "").strip():
        raise HTTPException(status_code=400, detail="Sube el comprobante de tu transferencia")
    if body.payment_method == "mercadopago":
        enabled = (await get_setting_value(db, "LODGING_MERCADOPAGO_ENABLED", "false")).lower()
        if enabled not in ("1", "true", "yes", "si", "sí", "on"):
            raise HTTPException(status_code=400, detail="MercadoPago aún no está habilitado")

    await db.execute(
        select(Restaurant.id).where(Restaurant.id == restaurant.id).with_for_update()
    )
    available = await unit_available_quantity(db, unit, body.check_in, body.check_out)
    if available < body.quantity:
        raise HTTPException(
            status_code=409,
            detail="Esa unidad ya no está disponible para las fechas elegidas",
        )

    selected_extras: list[tuple[LodgingExtra, int, Decimal]] = []
    seen_extras: set[str] = set()
    for selection in body.extras:
        key = str(selection.extra_id)
        if key in seen_extras:
            raise HTTPException(status_code=400, detail="No repitas el mismo extra")
        seen_extras.add(key)
        extra = await db.get(LodgingExtra, selection.extra_id)
        if (
            not extra
            or extra.restaurant_id != restaurant.id
            or not extra.is_active
            or (extra.unit_id is not None and extra.unit_id != unit.id)
        ):
            raise HTTPException(status_code=400, detail="Ese extra no está disponible")
        factor = 1
        if extra.charge_type == "night":
            factor = nights
        elif extra.charge_type == "guest":
            factor = body.adults + body.children
        extra_subtotal = (extra.price * factor * selection.quantity).quantize(Decimal("0.01"))
        selected_extras.append((extra, selection.quantity, extra_subtotal))

    nightly_total, cleaning, subtotal, breakdown, average_nightly, minimum = await unit_stay_prices(
        db, unit, body.check_in, body.check_out
    )
    room_subtotal = (subtotal * body.quantity).quantize(Decimal("0.01"))
    extras_total = sum((row[2] for row in selected_extras), Decimal("0.00"))
    subtotal = (room_subtotal + extras_total).quantize(Decimal("0.01"))
    coupon = None
    discount = Decimal("0.00")
    if body.coupon_code:
        coupon, discount, coupon_error = await evaluate_coupon(
            db, body.coupon_code, restaurant.id, subtotal
        )
        if coupon_error:
            raise HTTPException(status_code=400, detail=coupon_error)
        discount = min(discount, subtotal)
        coupon.current_uses = (coupon.current_uses or 0) + 1

    price_for_plan = max(subtotal - discount, Decimal("0.00"))
    client_fee = Decimal(await get_setting_value(db, "LODGING_CLIENT_FEE", "10.0"))
    business_fee = Decimal(await get_setting_value(db, "LODGING_BUSINESS_FEE", "5.0"))
    deposit_percent = Decimal(await get_setting_value(db, "LODGING_DEPOSIT_PERCENT", "20"))
    guest_extra = Decimal("0.00")
    plan = payment_plan(
        price_for_plan, body.payment_mode, client_fee, business_fee, deposit_percent
    )

    start_local = local_dt(body.check_in, unit.check_in_time or time(15, 0))
    end_local = local_dt(body.check_out, unit.check_out_time or time(12, 0))
    booking = RentalBooking(
        restaurant_id=restaurant.id,
        client_user_id=current_user.id,
        client_name=body.client_name.strip(),
        client_phone=(body.client_phone or "").strip() or None,
        start_at=to_utc(start_local),
        end_at=to_utc(end_local),
        booking_kind="lodging",
        adults=body.adults,
        children=body.children,
        payment_method=body.payment_method,
        arrival_time=(body.arrival_time or "").strip() or None,
        status="confirmed",
        is_block=False,
        coupon_id=coupon.id if coupon else None,
        coupon_code=(body.coupon_code or "").strip().upper() or None,
        discount_amount=discount,
        payment_mode=body.payment_mode,
        payment_status=plan["payment_status"],
        deposit_amount=plan["deposit_amount"],
        deposit_percent=plan["deposit_percent"],
        online_amount=plan["online_amount"],
        cash_due=plan["cash_due"],
        business_credit=plan["business_credit"],
        business_debt=plan["business_debt"],
        platform_fee=client_fee + business_fee,
        guest_service_fee=guest_extra,
        business_fee=business_fee,
        receipt_status=(
            "pending"
            if body.payment_method == "transfer" and body.payment_mode != "cash"
            else "none"
        ),
        proof_url=(body.proof_url or "").strip() or None,
        notes=(body.notes or "").strip() or None,
    )
    booking.items.append(RentalBookingItem(
        id=uuid.uuid4(),
        service_id=unit.id,
        name=unit.name,
        quantity=body.quantity,
        unit_price=average_nightly,
        duration_min=nights * 1440,
        start_at=to_utc(start_local),
        end_at=to_utc(end_local),
        subtotal=room_subtotal,
    ))
    for extra, quantity, extra_subtotal in selected_extras:
        booking.extras.append(RentalBookingExtra(
            id=uuid.uuid4(),
            extra_id=extra.id,
            name=extra.name,
            price=extra.price,
            charge_type=extra.charge_type,
            quantity=quantity,
            subtotal=extra_subtotal,
        ))
    db.add(booking)
    await db.commit()
    await db.refresh(booking)
    schedule_new_rental(str(booking.id))
    if booking.payment_method == "transfer" and booking.payment_mode != "cash":
        schedule_rental_validation(str(booking.id))
    return booking_out(booking, restaurant.name)


async def owner_units(db: AsyncSession, restaurant_id: str) -> list[BusinessService]:
    return await active_units(db, restaurant_id, include_inactive=True)


async def owner_bookings(db: AsyncSession, restaurant_id: str) -> list[RentalBooking]:
    rows = (
        await db.execute(
            select(RentalBooking)
            .where(
                RentalBooking.restaurant_id == restaurant_id,
                RentalBooking.booking_kind == "lodging",
            )
            .order_by(RentalBooking.start_at.desc())
            .limit(300)
        )
    ).scalars().all()
    return list(rows)
