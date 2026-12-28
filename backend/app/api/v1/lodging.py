from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_optional_user
from app.db.session import get_db
from app.models.business_service import BusinessService
from app.models.coupon import Coupon
from app.models.lodging_extra import LodgingExtra
from app.models.lodging_rate import LodgingRate
from app.models.lodging_review import LodgingReview
from app.models.rental_booking import RentalBooking, RentalBookingItem
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services import push_service
from app.services.audit_service import log_action
from app.schemas.lodging import (
    LodgingBlockIn,
    LodgingBookingIn,
    LodgingBookingOut,
    LodgingExtraIn,
    LodgingExtraOut,
    LodgingExtraUpdate,
    LodgingRateIn,
    LodgingRateOut,
    LodgingReviewIn,
    LodgingReviewOut,
    LodgingReviewReplyIn,
    LodgingStatusUpdate,
    LodgingUnitIn,
    LodgingUnitOut,
    LodgingUnitUpdate,
)
from app.services.file_service import delete_upload, save_upload
from app.services.restaurant_access import MANAGE_ROLES, have_role
from app.services.lodging_service import (
    amenities_list,
    amenities_text,
    availability_for,
    booking_out,
    create_lodging_booking,
    lodging_detail,
    lodging_review_rows,
    nights_between,
    owner_bookings,
    owner_units,
    reviewer_name,
    search_lodging,
    to_utc,
    local_dt,
    unit_available_quantity,
    unit_out,
)
from app.services.push_service import schedule_lodging_status
from app.services.restaurant_access import MANAGE_ROLES, have_role

router = APIRouter()


async def _lodging_restaurant(db: AsyncSession, restaurant_id: str) -> Restaurant:
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant or restaurant.business_type != "lodging":
        raise HTTPException(status_code=404, detail="Alojamiento no encontrado")
    return restaurant


async def _manage(db: AsyncSession, restaurant: Restaurant, user: User) -> None:
    if not await have_role(db, restaurant.id, user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No puedes administrar este alojamiento")


def _clean_review_photos(photos: list[str] | None) -> list[str]:
    result = []
    for url in photos or []:
        value = str(url or "").strip()
        if not value or len(value) > 500:
            continue
        if not value.startswith(("/static/", "http://", "https://")):
            continue
        if value not in result:
            result.append(value)
        if len(result) >= 6:
            break
    return result


def _unit_payload(body: LodgingUnitIn | LodgingUnitUpdate, *, creating: bool = False) -> dict:
    data = body.model_dump(exclude_unset=not creating)
    if "amenities" in data:
        data["amenities"] = amenities_text(data.get("amenities"))
    return data


@router.get("/filters")
async def lodging_filters(db: AsyncSession = Depends(get_db)):
    restaurants = list((await db.execute(
        select(Restaurant).where(
            Restaurant.business_type == "lodging",
            Restaurant.status == "active",
            Restaurant.public_page_enabled.is_(True),
        )
    )).scalars().all())
    zones = sorted({r.neighborhood for r in restaurants if r.neighborhood})
    units = list((await db.execute(
        select(BusinessService).where(
            BusinessService.restaurant_id.in_([r.id for r in restaurants]),
            BusinessService.is_rental.is_(True),
            BusinessService.is_active.is_(True),
        )
    )).scalars().all()) if restaurants else []
    amenities: list[str] = []
    for unit in units:
        for item in amenities_list(unit.amenities):
            if item not in amenities:
                amenities.append(item)
    return {
        "zones": zones,
        "amenities": sorted(amenities),
        "types": [
            {"value": "hotel", "label": "Hotel"},
            {"value": "house", "label": "Casa"},
            {"value": "cabin", "label": "Cabaña"},
            {"value": "apartment", "label": "Departamento"},
            {"value": "room", "label": "Habitación"},
        ],
    }


@router.get("/search")
async def lodging_search(
    q: str | None = None,
    zone: str | None = None,
    lodging_type: str | None = None,
    guests: int | None = Query(default=None, ge=1, le=100),
    check_in: str | None = None,
    check_out: str | None = None,
    min_price: Decimal | None = Query(default=None, ge=0),
    max_price: Decimal | None = Query(default=None, ge=0),
    amenities: str | None = None,
    sort: str = "recommended",
    db: AsyncSession = Depends(get_db),
):
    try:
        check_in_date = date.fromisoformat(check_in) if check_in else None
        check_out_date = date.fromisoformat(check_out) if check_out else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Fechas inválidas") from exc
    if (check_in_date and not check_out_date) or (check_out_date and not check_in_date):
        raise HTTPException(status_code=400, detail="Indica llegada y salida")
    if check_in_date and check_out_date and check_out_date <= check_in_date:
        raise HTTPException(status_code=400, detail="La salida debe ser después de la llegada")
    results = await search_lodging(
        db,
        q=q,
        zone=zone,
        lodging_type=lodging_type,
        guests=guests,
        check_in=check_in_date,
        check_out=check_out_date,
        min_price=min_price,
        max_price=max_price,
        amenities=[item.strip() for item in (amenities or "").split(",") if item.strip()],
        sort=sort,
    )
    return [row.model_dump() for row in results]


@router.get("/my-bookings", response_model=list[LodgingBookingOut])
async def my_lodging_bookings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rows = list((await db.execute(
        select(RentalBooking)
        .where(
            RentalBooking.client_user_id == current_user.id,
            RentalBooking.booking_kind == "lodging",
        )
        .order_by(RentalBooking.start_at.desc())
        .limit(100)
    )).scalars().all())
    names = {
        str(r.id): r.name
        for r in (await db.execute(
            select(Restaurant).where(
                Restaurant.id.in_({row.restaurant_id for row in rows})
            )
        )).scalars().all()
    } if rows else {}
    reviews = {
        row.booking_id: row
        for row in (await db.execute(
            select(LodgingReview).where(
                LodgingReview.booking_id.in_({row.id for row in rows})
            )
        )).scalars().all()
    } if rows else {}
    return [
        booking_out(row, names.get(str(row.restaurant_id)), reviews.get(row.id))
        for row in rows
    ]


@router.get("/{restaurant_id}")
async def lodging_property(
    restaurant_id: str,
    check_in: str | None = None,
    check_out: str | None = None,
    guests: int | None = Query(default=None, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: User | None = Depends(get_optional_user),
):
    try:
        check_in_date = date.fromisoformat(check_in) if check_in else None
        check_out_date = date.fromisoformat(check_out) if check_out else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Fechas inválidas") from exc
    if (check_in_date and not check_out_date) or (check_out_date and not check_in_date):
        raise HTTPException(status_code=400, detail="Indica llegada y salida")
    if check_in_date and check_out_date and check_out_date <= check_in_date:
        raise HTTPException(status_code=400, detail="La salida debe ser después de la llegada")
    detail = await lodging_detail(
        db,
        restaurant_id,
        check_in=check_in_date,
        check_out=check_out_date,
        guests=guests,
    )
    if not detail:
        raise HTTPException(status_code=404, detail="Alojamiento no encontrado")
    return detail


@router.get("/{restaurant_id}/reviews", response_model=list[LodgingReviewOut])
async def lodging_reviews(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    return await lodging_review_rows(db, restaurant.id)


@router.get("/{restaurant_id}/availability")
async def lodging_availability(
    restaurant_id: str,
    check_in: str,
    check_out: str,
    guests: int = Query(default=1, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    try:
        check_in_date = date.fromisoformat(check_in)
        check_out_date = date.fromisoformat(check_out)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Fechas inválidas") from exc
    result, _ = await availability_for(
        db,
        restaurant_id,
        check_in=check_in_date,
        check_out=check_out_date,
        guests=guests,
    )
    return result.model_dump()


@router.post("/{restaurant_id}/bookings", response_model=LodgingBookingOut, status_code=201)
async def create_booking(
    restaurant_id: str,
    body: LodgingBookingIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await create_lodging_booking(db, restaurant_id, body, current_user)


@router.get("/{restaurant_id}/units", response_model=list[LodgingUnitOut])
async def list_units(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    return [unit_out(unit) for unit in await owner_units(db, str(restaurant.id))]


@router.post("/{restaurant_id}/units", response_model=LodgingUnitOut, status_code=201)
async def create_unit(
    restaurant_id: str,
    body: LodgingUnitIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    data = _unit_payload(body, creating=True)
    unit = BusinessService(
        restaurant_id=restaurant.id,
        is_rental=True,
        duration_min=1440,
        **data,
    )
    db.add(unit)
    await db.commit()
    await db.refresh(unit)
    return unit_out(unit)


@router.patch("/{restaurant_id}/units/{unit_id}", response_model=LodgingUnitOut)
async def update_unit(
    restaurant_id: str,
    unit_id: str,
    body: LodgingUnitUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        unit_uuid = uuid.UUID(unit_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unidad no encontrada") from None
    unit = await db.get(BusinessService, unit_uuid)
    if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
        raise HTTPException(status_code=404, detail="Unidad no encontrada")
    for key, value in _unit_payload(body).items():
        setattr(unit, key, value)
    await db.commit()
    await db.refresh(unit)
    return unit_out(unit)


@router.delete("/{restaurant_id}/units/{unit_id}", status_code=204)
async def delete_unit(
    restaurant_id: str,
    unit_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        unit_uuid = uuid.UUID(unit_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unidad no encontrada") from None
    unit = await db.get(BusinessService, unit_uuid)
    if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
        raise HTTPException(status_code=404, detail="Unidad no encontrada")
    image_url = unit.image_url
    await db.delete(unit)
    await db.commit()
    await delete_upload(image_url, db=db)
    return Response(status_code=204)


@router.post("/{restaurant_id}/units/{unit_id}/image")
async def upload_unit_image(
    restaurant_id: str,
    unit_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        unit_uuid = uuid.UUID(unit_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unidad no encontrada") from None
    unit = await db.get(BusinessService, unit_uuid)
    if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
        raise HTTPException(status_code=404, detail="Unidad no encontrada")
    try:
        url = await save_upload(file, size=1200, db=db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await delete_upload(unit.image_url, db=db)
    unit.image_url = url
    await db.commit()
    return {"image_url": url}


@router.get("/{restaurant_id}/rates", response_model=list[LodgingRateOut])
async def list_rates(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    rows = list((await db.execute(
        select(LodgingRate)
        .join(BusinessService, BusinessService.id == LodgingRate.unit_id)
        .where(BusinessService.restaurant_id == restaurant.id)
        .order_by(LodgingRate.start_date)
    )).scalars().all())
    return [
        LodgingRateOut(
            id=row.id, unit_id=row.unit_id, name=row.name,
            start_date=row.start_date, end_date=row.end_date,
            price_per_night=row.price_per_night, min_nights=row.min_nights,
        )
        for row in rows
    ]


@router.post(
    "/{restaurant_id}/units/{unit_id}/rates",
    response_model=LodgingRateOut,
    status_code=201,
)
async def create_rate(
    restaurant_id: str,
    unit_id: str,
    body: LodgingRateIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        unit_uuid = uuid.UUID(unit_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unidad no encontrada") from None
    unit = await db.get(BusinessService, unit_uuid)
    if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
        raise HTTPException(status_code=404, detail="Unidad no encontrada")
    if body.end_date < body.start_date:
        raise HTTPException(status_code=400, detail="La fecha final debe ser posterior a la inicial")
    overlap = await db.scalar(
        select(LodgingRate).where(
            LodgingRate.unit_id == unit.id,
            LodgingRate.start_date <= body.end_date,
            LodgingRate.end_date >= body.start_date,
        )
    )
    if overlap:
        raise HTTPException(
            status_code=400,
            detail="Ya existe una tarifa para esas fechas. Elimínala o ajusta el rango.",
        )
    rate = LodgingRate(
        unit_id=unit.id,
        name=body.name.strip(),
        start_date=body.start_date,
        end_date=body.end_date,
        price_per_night=body.price_per_night,
        min_nights=body.min_nights,
    )
    db.add(rate)
    await db.commit()
    await db.refresh(rate)
    return LodgingRateOut(
        id=rate.id, unit_id=rate.unit_id, name=rate.name,
        start_date=rate.start_date, end_date=rate.end_date,
        price_per_night=rate.price_per_night, min_nights=rate.min_nights,
    )


@router.delete("/{restaurant_id}/rates/{rate_id}", status_code=204)
async def delete_rate(
    restaurant_id: str,
    rate_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        rate_uuid = uuid.UUID(rate_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Tarifa no encontrada") from None
    rate = await db.get(LodgingRate, rate_uuid)
    if not rate:
        raise HTTPException(status_code=404, detail="Tarifa no encontrada")
    unit = await db.get(BusinessService, rate.unit_id)
    if not unit or unit.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Tarifa no encontrada")
    await db.delete(rate)
    await db.commit()
    return Response(status_code=204)


@router.get("/{restaurant_id}/extras", response_model=list[LodgingExtraOut])
async def list_extras(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    rows = list((await db.execute(
        select(LodgingExtra)
        .where(LodgingExtra.restaurant_id == restaurant.id)
        .order_by(LodgingExtra.sort_order, LodgingExtra.name)
    )).scalars().all())
    return [
        LodgingExtraOut(
            id=row.id, restaurant_id=row.restaurant_id, unit_id=row.unit_id,
            name=row.name, description=row.description, price=row.price,
            charge_type=row.charge_type, is_active=row.is_active,
            sort_order=row.sort_order,
        )
        for row in rows
    ]


@router.post("/{restaurant_id}/extras", response_model=LodgingExtraOut, status_code=201)
async def create_extra(
    restaurant_id: str,
    body: LodgingExtraIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    if body.unit_id is not None:
        unit = await db.get(BusinessService, body.unit_id)
        if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
            raise HTTPException(status_code=404, detail="Unidad no encontrada")
    extra = LodgingExtra(
        restaurant_id=restaurant.id,
        unit_id=body.unit_id,
        name=body.name.strip(),
        description=(body.description or "").strip() or None,
        price=body.price,
        charge_type=body.charge_type,
        is_active=body.is_active,
        sort_order=body.sort_order,
    )
    db.add(extra)
    await db.commit()
    await db.refresh(extra)
    return LodgingExtraOut(
        id=extra.id, restaurant_id=extra.restaurant_id, unit_id=extra.unit_id,
        name=extra.name, description=extra.description, price=extra.price,
        charge_type=extra.charge_type, is_active=extra.is_active,
        sort_order=extra.sort_order,
    )


@router.patch("/{restaurant_id}/extras/{extra_id}", response_model=LodgingExtraOut)
async def update_extra(
    restaurant_id: str,
    extra_id: str,
    body: LodgingExtraUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        extra_uuid = uuid.UUID(extra_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Extra no encontrado") from None
    extra = await db.get(LodgingExtra, extra_uuid)
    if not extra or extra.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Extra no encontrado")
    data = body.model_dump(exclude_unset=True)
    if "description" in data:
        data["description"] = (data["description"] or "").strip() or None
    if "name" in data and data["name"] is not None:
        data["name"] = data["name"].strip()
    if data.get("unit_id") is not None:
        unit = await db.get(BusinessService, data["unit_id"])
        if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
            raise HTTPException(status_code=404, detail="Unidad no encontrada")
    for key, value in data.items():
        setattr(extra, key, value)
    await db.commit()
    await db.refresh(extra)
    return LodgingExtraOut(
        id=extra.id, restaurant_id=extra.restaurant_id, unit_id=extra.unit_id,
        name=extra.name, description=extra.description, price=extra.price,
        charge_type=extra.charge_type, is_active=extra.is_active,
        sort_order=extra.sort_order,
    )


@router.delete("/{restaurant_id}/extras/{extra_id}", status_code=204)
async def delete_extra(
    restaurant_id: str,
    extra_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        extra_uuid = uuid.UUID(extra_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Extra no encontrado") from None
    extra = await db.get(LodgingExtra, extra_uuid)
    if not extra or extra.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Extra no encontrado")
    await db.delete(extra)
    await db.commit()
    return Response(status_code=204)


@router.get("/{restaurant_id}/bookings", response_model=list[LodgingBookingOut])
async def list_bookings(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    return [
        booking_out(row, restaurant.name)
        for row in await owner_bookings(db, str(restaurant.id))
    ]


@router.patch("/{restaurant_id}/bookings/{booking_id}", response_model=LodgingBookingOut)
async def update_booking_status(
    restaurant_id: str,
    booking_id: str,
    body: LodgingStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    try:
        booking_uuid = uuid.UUID(booking_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Reserva no encontrada") from None
    booking = await db.get(RentalBooking, booking_uuid)
    if (
        not booking
        or booking.restaurant_id != restaurant.id
        or booking.booking_kind != "lodging"
    ):
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    if booking.status == "checked_in" and body.status == "no_show":
        raise HTTPException(
            status_code=400,
            detail="La llegada ya fue confirmada; no se puede marcar como no-show",
        )
    booking.status = body.status
    if (
        body.status == "checked_out"
        and (booking.payment_method or "cash") == "cash"
        and booking.payment_status != "paid"
    ):
        booking.payment_status = "paid"
        booking.paid_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(booking)
    schedule_lodging_status(str(booking.id), body.status)
    return booking_out(booking, restaurant.name)


@router.post("/{restaurant_id}/bookings/{booking_id}/cancel", response_model=LodgingBookingOut)
async def cancel_booking(
    restaurant_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    try:
        booking_uuid = uuid.UUID(booking_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Reserva no encontrada") from None
    booking = await db.get(RentalBooking, booking_uuid)
    if (
        not booking
        or booking.restaurant_id != restaurant.id
        or booking.booking_kind != "lodging"
    ):
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    is_client = booking.client_user_id == current_user.id
    is_staff = await have_role(db, restaurant.id, current_user, MANAGE_ROLES)
    if not is_client and not is_staff:
        raise HTTPException(status_code=403, detail="No puedes cancelar esta reserva")
    if booking.status in ("cancelled", "checked_out"):
        raise HTTPException(status_code=400, detail="La reserva ya está cerrada")
    if booking.status == "checked_in" and is_client:
        raise HTTPException(status_code=400, detail="Ya hiciste check-in; habla con el alojamiento")

    now = datetime.now(timezone.utc)
    start = booking.start_at
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    hours = max(0.0, (start - now).total_seconds() / 3600)
    online = booking.online_amount or Decimal("0")
    if is_staff:
        refund = online
    elif hours >= 24:
        refund = online
    elif hours >= 12:
        refund = (online * Decimal("0.50")).quantize(Decimal("0.01"))
    else:
        refund = Decimal("0.00")

    booking.refund_amount = refund.quantize(Decimal("0.01"))
    booking.status = "cancelled"
    if booking.refund_amount > 0:
        booking.payment_status = "refund_pending"
    elif online <= 0:
        booking.payment_status = "cancelled"
    if booking.coupon_id:
        coupon = await db.get(Coupon, booking.coupon_id)
        if coupon and (coupon.current_uses or 0) > 0:
            coupon.current_uses -= 1
    await log_action(
        db,
        current_user.id,
        "lodging.booking.cancel",
        "rental_booking",
        booking.id,
        {
            "by_business": bool(is_staff and not is_client),
            "refund": str(booking.refund_amount),
            "hours_before": round(hours, 2),
        },
    )
    await db.commit()
    await db.refresh(booking)
    schedule_lodging_status(str(booking.id), "cancelled")
    return booking_out(booking, restaurant.name)


@router.post("/{restaurant_id}/bookings/{booking_id}/checkin", response_model=LodgingBookingOut)
async def checkin_booking(
    restaurant_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    try:
        booking_uuid = uuid.UUID(booking_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Reserva no encontrada") from None
    booking = await db.get(RentalBooking, booking_uuid)
    if (
        not booking
        or booking.restaurant_id != restaurant.id
        or booking.booking_kind != "lodging"
    ):
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    is_client = booking.client_user_id == current_user.id
    is_staff = await have_role(db, restaurant.id, current_user, MANAGE_ROLES)
    if not is_client and not is_staff:
        raise HTTPException(status_code=403, detail="No puedes confirmar esta reserva")
    if booking.status in ("cancelled", "checked_out"):
        raise HTTPException(status_code=400, detail="La reserva ya está cerrada")
    booking.status = "checked_in"
    await log_action(
        db,
        current_user.id,
        "lodging.booking.checkin",
        "rental_booking",
        booking.id,
        {"by_client": bool(is_client and not is_staff)},
    )
    await db.commit()
    await db.refresh(booking)
    schedule_lodging_status(str(booking.id), "checkin")
    return booking_out(booking, restaurant.name)


@router.post(
    "/{restaurant_id}/bookings/{booking_id}/review",
    status_code=201,
    response_model=LodgingReviewOut,
)
async def review_lodging_booking(
    restaurant_id: str,
    booking_id: str,
    body: LodgingReviewIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    try:
        booking_uuid = uuid.UUID(booking_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Reserva no encontrada") from None
    booking = await db.get(RentalBooking, booking_uuid)
    if (
        not booking
        or booking.restaurant_id != restaurant.id
        or booking.booking_kind != "lodging"
    ):
        raise HTTPException(status_code=404, detail="Reserva no encontrada")
    if booking.client_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes calificar esta estancia")
    if booking.status != "checked_out":
        raise HTTPException(
            status_code=400,
            detail="Solo puedes calificar estancias finalizadas",
        )
    existing = await db.scalar(
        select(LodgingReview).where(LodgingReview.booking_id == booking.id)
    )
    if existing:
        raise HTTPException(status_code=400, detail="Ya calificaste esta estancia")

    review = LodgingReview(
        booking_id=booking.id,
        restaurant_id=restaurant.id,
        user_id=current_user.id,
        rating=body.rating,
        comment=(body.comment or "").strip() or None,
        photos=_clean_review_photos(body.photos),
    )
    unit_name = booking.items[0].name if booking.items else None
    author = reviewer_name(booking.client_name)
    db.add(review)
    await db.flush()
    average = await db.scalar(
        select(func.avg(LodgingReview.rating)).where(
            LodgingReview.restaurant_id == restaurant.id
        )
    )
    if average is not None:
        restaurant.rating = round(float(average), 1)
    await db.commit()
    await db.refresh(review)
    push_service.schedule_business_review(str(review.id), source="lodging")
    return {
        "id": review.id,
        "rating": int(review.rating),
        "comment": review.comment,
        "photos": list(review.photos or []),
        "reply": review.reply,
        "replied_at": review.replied_at,
        "attended_at": review.attended_at,
        "author": author,
        "unit_name": unit_name,
        "created_at": review.created_at,
    }


async def _lodging_review_response(
    db: AsyncSession, review: LodgingReview
) -> dict:
    booking = await db.get(RentalBooking, review.booking_id)
    unit_name = booking.items[0].name if booking and booking.items else None
    author = reviewer_name(booking.client_name if booking else None)
    return {
        "id": review.id,
        "rating": int(review.rating),
        "comment": review.comment,
        "photos": list(review.photos or []),
        "reply": review.reply,
        "replied_at": review.replied_at,
        "attended_at": review.attended_at,
        "author": author,
        "unit_name": unit_name,
        "created_at": review.created_at,
    }


async def _managed_lodging_review(
    db: AsyncSession, restaurant: Restaurant, review_id: str, current_user: User
) -> LodgingReview:
    await _manage(db, restaurant, current_user)
    try:
        review_uuid = uuid.UUID(review_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Reseña no encontrada") from None
    review = await db.get(LodgingReview, review_uuid)
    if not review or review.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Reseña no encontrada")
    return review


@router.post(
    "/{restaurant_id}/reviews/{review_id}/reply",
    response_model=LodgingReviewOut,
)
async def reply_lodging_review(
    restaurant_id: str,
    review_id: str,
    body: LodgingReviewReplyIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    review = await _managed_lodging_review(db, restaurant, review_id, current_user)

    reply = body.reply.strip()
    if len(reply) < 2:
        raise HTTPException(status_code=400, detail="Escribe una respuesta")
    now = datetime.now(timezone.utc)
    review.reply = reply
    review.replied_at = now
    review.replied_by = current_user.id
    if not review.attended_at:
        review.attended_at = now
        review.attended_by = current_user.id
    await db.commit()
    await db.refresh(review)
    return await _lodging_review_response(db, review)


@router.post(
    "/{restaurant_id}/reviews/{review_id}/attend",
    response_model=LodgingReviewOut,
)
async def attend_lodging_review(
    restaurant_id: str,
    review_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    review = await _managed_lodging_review(db, restaurant, review_id, current_user)
    if not review.attended_at:
        review.attended_at = datetime.now(timezone.utc)
        review.attended_by = current_user.id
        await db.commit()
        await db.refresh(review)
    return await _lodging_review_response(db, review)


@router.delete(
    "/{restaurant_id}/reviews/{review_id}/attend",
    response_model=LodgingReviewOut,
)
async def reopen_lodging_review(
    restaurant_id: str,
    review_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    review = await _managed_lodging_review(db, restaurant, review_id, current_user)
    if review.attended_at:
        review.attended_at = None
        review.attended_by = None
        await db.commit()
        await db.refresh(review)
    return await _lodging_review_response(db, review)


@router.post("/{restaurant_id}/blocks", response_model=LodgingBookingOut, status_code=201)
async def create_block(
    restaurant_id: str,
    body: LodgingBlockIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _lodging_restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    unit = await db.get(BusinessService, body.unit_id)
    if not unit or unit.restaurant_id != restaurant.id or not unit.is_rental:
        raise HTTPException(status_code=404, detail="Unidad no encontrada")
    nights = nights_between(body.check_in, body.check_out)
    if nights <= 0:
        raise HTTPException(status_code=400, detail="La salida debe ser después de la llegada")
    available = await unit_available_quantity(db, unit, body.check_in, body.check_out)
    if available < body.quantity:
        raise HTTPException(status_code=409, detail="No hay disponibilidad para ese bloqueo")
    start_local = local_dt(body.check_in, unit.check_in_time or time(15, 0))
    end_local = local_dt(body.check_out, unit.check_out_time or time(12, 0))
    booking = RentalBooking(
        restaurant_id=restaurant.id,
        client_name="Bloqueo",
        start_at=to_utc(start_local),
        end_at=to_utc(end_local),
        booking_kind="lodging",
        status="confirmed",
        is_block=True,
        payment_mode="cash",
        payment_method="cash",
        payment_status="none",
        notes=body.notes,
    )
    booking.items.append(RentalBookingItem(
        id=uuid.uuid4(),
        service_id=unit.id,
        name=unit.name,
        quantity=body.quantity,
        unit_price=unit.price,
        duration_min=nights * 1440,
        start_at=to_utc(start_local),
        end_at=to_utc(end_local),
        subtotal=Decimal("0"),
    ))
    db.add(booking)
    await db.commit()
    await db.refresh(booking)
    return booking_out(booking, restaurant.name)
