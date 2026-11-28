import calendar
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_optional_user
from app.db.session import get_db
from app.models.appointment import Appointment
from app.models.appointment_debt import AppointmentDebt
from app.models.business_service import BusinessService
from app.models.business_staff import BusinessStaff
from app.models.restaurant import Restaurant
from app.models.restaurant_schedule import RestaurantSchedule
from app.models.user import User
from app.schemas.agenda import (
    AppointmentIn,
    AppointmentOut,
    AppointmentProof,
    AppointmentReassign,
    AppointmentStatusUpdate,
    ServiceIn,
    ServiceOut,
    ServiceUpdate,
    StaffIn,
    StaffOut,
    StaffUpdate,
)
from app.services.appointment_payment_service import payment_plan, schedule_validation
from app.services.appointment_settlement_service import (
    MAX_UNPAID_NO_SHOWS,
    assign_pending_debts,
    business_balance,
    cancel_appointment,
    complete_appointment,
    count_pending_debts,
    no_show_appointment,
)
from app.services.coverage_service import ensure_coverage
from app.services.geocode_service import geocode_address
from app.services.order_service import get_setting_value
from app.services.push_service import (
    schedule_appointment_status,
    schedule_new_appointment,
    schedule_reassign_request,
    schedule_reassign_result,
)
from app.services.restaurant_access import MANAGE_ROLES, have_role

router = APIRouter()
LOCAL_TZ = ZoneInfo("America/Mexico_City")
SLOT_STEP = 15
ACTIVE_STATUSES = ("pending", "confirmed")


def _today() -> date:
    return datetime.now(LOCAL_TZ).date()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=LOCAL_TZ)
    return value.astimezone(timezone.utc)


def _service_out(item: BusinessService) -> ServiceOut:
    return ServiceOut(
        id=item.id, name=item.name, description=item.description,
        duration_min=item.duration_min, price=item.price,
        requires_address=bool(item.requires_address),
        is_active=item.is_active, sort_order=item.sort_order,
    )


def _staff_out(item: BusinessStaff) -> StaffOut:
    return StaffOut(
        id=item.id, name=item.name, role=item.role,
        is_active=item.is_active, sort_order=item.sort_order,
    )


def _appointment_out(a: Appointment, service_name: str | None = None,
                     staff_name: str | None = None,
                     restaurant_name: str | None = None) -> AppointmentOut:
    return AppointmentOut(
        id=a.id,
        restaurant_id=a.restaurant_id,
        service_id=a.service_id,
        staff_id=a.staff_id,
        service_name=service_name,
        staff_name=staff_name,
        restaurant_name=restaurant_name,
        client_name=a.client_name,
        client_phone=a.client_phone,
        service_address=a.service_address,
        service_lat=a.service_lat,
        service_lng=a.service_lng,
        start_at=a.start_at,
        end_at=a.end_at,
        status=a.status,
        price=a.price,
        payment_mode=a.payment_mode,
        payment_status=a.payment_status,
        deposit_amount=a.deposit_amount,
        deposit_percent=a.deposit_percent,
        online_amount=a.online_amount,
        cash_due=a.cash_due,
        business_credit=a.business_credit,
        business_debt=a.business_debt,
        platform_fee=a.platform_fee,
        business_fee=a.business_fee,
        payment_reference=a.payment_reference,
        receipt_status=a.receipt_status,
        proof_url=a.proof_url,
        paid_at=a.paid_at,
        refund_amount=a.refund_amount,
        reassign_status=a.reassign_status,
        reassign_requested_at=a.reassign_requested_at,
        notes=a.notes,
    )


async def _restaurant(db: AsyncSession, restaurant_id: str) -> Restaurant:
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    return restaurant


async def _manage(db: AsyncSession, restaurant: Restaurant, user: User) -> None:
    if not await have_role(db, restaurant.id, user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No puedes administrar este negocio")


def _agenda_active(restaurant: Restaurant) -> bool:
    if not restaurant.appointments_enabled:
        return False
    if not restaurant.affiliation_expires_at:
        return False
    return restaurant.affiliation_expires_at >= _today()


async def _schedule(db: AsyncSession, restaurant_id) -> list[RestaurantSchedule]:
    result = await db.execute(
        select(RestaurantSchedule).where(RestaurantSchedule.restaurant_id == restaurant_id)
    )
    return list(result.scalars().all())


async def _services(db: AsyncSession, restaurant_id, only_active: bool = False) -> list[BusinessService]:
    query = select(BusinessService).where(BusinessService.restaurant_id == restaurant_id)
    if only_active:
        query = query.where(BusinessService.is_active.is_(True))
    query = query.order_by(BusinessService.sort_order, BusinessService.name)
    return list((await db.execute(query)).scalars().all())


async def _staff(db: AsyncSession, restaurant_id, only_active: bool = False) -> list[BusinessStaff]:
    query = select(BusinessStaff).where(BusinessStaff.restaurant_id == restaurant_id)
    if only_active:
        query = query.where(BusinessStaff.is_active.is_(True))
    query = query.order_by(BusinessStaff.sort_order, BusinessStaff.name)
    return list((await db.execute(query)).scalars().all())


async def _day_appointments(db: AsyncSession, restaurant_id, target: date) -> list[Appointment]:
    start = datetime.combine(target, time(0, 0), tzinfo=LOCAL_TZ)
    end = start + timedelta(days=1)
    result = await db.execute(
        select(Appointment).where(
            Appointment.restaurant_id == restaurant_id,
            Appointment.start_at >= start.astimezone(timezone.utc),
            Appointment.start_at < end.astimezone(timezone.utc),
        )
    )
    return list(result.scalars().all())


def _overlaps(a_start, a_end, b_start, b_end) -> bool:
    return a_start < b_end and a_end > b_start


def _day_slots(
    target: date,
    duration_min: int,
    schedule: list[RestaurantSchedule],
    staff: list[BusinessStaff],
    appointments: list[Appointment],
    staff_id=None,
) -> list[datetime]:
    weekday = target.weekday()
    rows = [r for r in schedule if r.day_of_week == weekday and not r.is_closed]
    if not rows or not staff:
        return []
    selected_staff = [
        s for s in staff
        if not staff_id or str(s.id) == str(staff_id)
    ]
    if not selected_staff:
        return []
    now = datetime.now(LOCAL_TZ)
    slots = []
    busy = [
        (a.staff_id, a.start_at, a.end_at)
        for a in appointments if a.status in ACTIVE_STATUSES
    ]
    for row in rows:
        open_at = datetime.combine(target, row.open_time, tzinfo=LOCAL_TZ)
        close_at = datetime.combine(target, row.close_time, tzinfo=LOCAL_TZ)
        if close_at <= open_at:
            continue
        candidate = open_at
        while candidate + timedelta(minutes=duration_min) <= close_at:
            end = candidate + timedelta(minutes=duration_min)
            if candidate > now:
                if staff_id:
                    free = not any(
                        str(sid) == str(staff_id) and _overlaps(candidate, end, s, e)
                        for sid, s, e in busy
                    )
                    if free:
                        slots.append(candidate)
                else:
                    for person in selected_staff:
                        if not any(
                            str(sid) == str(person.id) and _overlaps(candidate, end, s, e)
                            for sid, s, e in busy
                        ):
                            slots.append(candidate)
                            break
            candidate += timedelta(minutes=SLOT_STEP)
    return slots


def _parse_local_start(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Horario inválido") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_TZ)
    return parsed.astimezone(LOCAL_TZ)


@router.get("/{restaurant_id}/info")
async def agenda_info(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    services = await _services(db, restaurant.id, only_active=True)
    staff = await _staff(db, restaurant.id, only_active=True)
    schedule = await _schedule(db, restaurant.id)
    affiliation_active = (
        restaurant.affiliation_expires_at is not None
        and restaurant.affiliation_expires_at >= _today()
    )
    viewer_debts = {"count": 0, "amount": "0"}
    if current_user:
        result = await db.execute(
            select(
                func.count(AppointmentDebt.id),
                func.coalesce(func.sum(AppointmentDebt.amount), 0),
            ).where(
                AppointmentDebt.user_id == current_user.id,
                AppointmentDebt.status == "pending",
            )
        )
        count, amount = result.one()
        viewer_debts = {"count": int(count or 0), "amount": str(amount or 0)}
    return {
        "restaurant": {
            "id": str(restaurant.id),
            "name": restaurant.name,
            "slug": restaurant.slug,
            "appointments_enabled": restaurant.appointments_enabled,
            "affiliation_active": affiliation_active,
            "booking_active": _agenda_active(restaurant),
            "schedule_configured": any(not r.is_closed for r in schedule),
        },
        "viewer": viewer_debts,
        "services": [_service_out(s) for s in services],
        "staff": [_staff_out(s) for s in staff],
        "payment": {
            "client_fee": str(await get_setting_value(db, "APP_APPOINTMENT_CLIENT_FEE", "5.0")),
            "business_fee": str(await get_setting_value(db, "APP_APPOINTMENT_BUSINESS_FEE", "5.0")),
            "deposit_percent": str(await get_setting_value(db, "APP_APPOINTMENT_DEPOSIT_PERCENT", "20")),
            "bank_name": (await get_setting_value(db, "BANK_NAME", "")).strip(),
            "bank_holder": (await get_setting_value(db, "BANK_ACCOUNT_HOLDER", "")).strip(),
            "bank_clabe": (await get_setting_value(db, "BANK_CLABE", "")).strip(),
        },
        "schedule": [
            {
                "day_of_week": r.day_of_week,
                "open_time": r.open_time.strftime("%H:%M"),
                "close_time": r.close_time.strftime("%H:%M"),
                "is_closed": r.is_closed,
            }
            for r in schedule
        ],
    }


@router.get("/{restaurant_id}/availability")
async def agenda_month(
    restaurant_id: str,
    month: str = Query(pattern=r"^\d{4}-\d{2}$"),
    service_id: str | None = None,
    staff_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    _: User | None = Depends(get_optional_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    if not _agenda_active(restaurant):
        return {"active": False, "days": []}
    services = await _services(db, restaurant.id, only_active=True)
    service = next((s for s in services if str(s.id) == str(service_id)), None) if service_id else (services[0] if services else None)
    if not service:
        return {"active": True, "days": []}
    staff = await _staff(db, restaurant.id, only_active=True)
    schedule = await _schedule(db, restaurant.id)

    year, month_num = (int(part) for part in month.split("-"))
    days_in_month = calendar.monthrange(year, month_num)[1]
    days = []
    for day_num in range(1, days_in_month + 1):
        target = date(year, month_num, day_num)
        appointments = await _day_appointments(db, restaurant.id, target)
        slots = _day_slots(target, service.duration_min, schedule, staff, appointments, staff_id)
        if slots:
            days.append({"date": target.isoformat(), "count": len(slots)})
    return {"active": True, "service_id": str(service.id), "days": days}


@router.get("/{restaurant_id}/slots")
async def agenda_day(
    restaurant_id: str,
    date_str: str = Query(alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$"),
    service_id: str | None = None,
    staff_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    _: User | None = Depends(get_optional_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    if not _agenda_active(restaurant):
        raise HTTPException(status_code=400, detail="Este negocio no tiene agenda activa")
    services = await _services(db, restaurant.id, only_active=True)
    service = next((s for s in services if str(s.id) == str(service_id)), None) if service_id else None
    if not service:
        raise HTTPException(status_code=400, detail="Elige un servicio")
    staff = await _staff(db, restaurant.id, only_active=True)
    schedule = await _schedule(db, restaurant.id)
    target = date.fromisoformat(date_str)
    appointments = await _day_appointments(db, restaurant.id, target)
    slots = _day_slots(target, service.duration_min, schedule, staff, appointments, staff_id)
    return {
        "date": target.isoformat(),
        "duration_min": service.duration_min,
        "slots": [slot.strftime("%H:%M") for slot in slots],
    }


@router.post("/{restaurant_id}/appointments", response_model=AppointmentOut, status_code=201)
async def create_appointment(
    restaurant_id: str,
    body: AppointmentIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.is_guest and not current_user.phone_verified:
        raise HTTPException(
            status_code=403,
            detail="Confirma tu teléfono por WhatsApp antes de agendar.",
        )
    restaurant = await _restaurant(db, restaurant_id)
    if not _agenda_active(restaurant):
        raise HTTPException(status_code=400, detail="Este negocio no tiene agenda activa")
    services = await _services(db, restaurant.id, only_active=True)
    service = next((s for s in services if str(s.id) == str(body.service_id)), None)
    if not service:
        raise HTTPException(status_code=400, detail="Servicio no disponible")
    staff_list = await _staff(db, restaurant.id, only_active=True)
    if body.staff_id:
        staff = next((s for s in staff_list if str(s.id) == str(body.staff_id)), None)
        if not staff:
            raise HTTPException(
                status_code=400,
                detail="Ese profesional ya no está disponible. Elige otro profesional.",
            )
    else:
        staff = None

    start_local = _parse_local_start(body.start_at)
    if start_local.date() < _today():
        raise HTTPException(status_code=400, detail="Esa fecha ya pasó")
    if start_local.minute % SLOT_STEP != 0 or start_local.second != 0:
        raise HTTPException(status_code=400, detail="Elige un horario válido")
    end_local = start_local + timedelta(minutes=service.duration_min)
    schedule = await _schedule(db, restaurant.id)
    rows = [r for r in schedule if r.day_of_week == start_local.weekday() and not r.is_closed]
    if not rows:
        raise HTTPException(
            status_code=400,
            detail="El negocio no abre ese día. Elige otra fecha.",
        )
    inside = any(
        start_local.time() >= r.open_time and end_local.time() <= r.close_time
        for r in rows
    )
    if not inside:
        raise HTTPException(
            status_code=400,
            detail="Ese horario ya no está dentro del horario de atención. Elige otro.",
        )

    # Serializa las reservas del negocio y las deudas del cliente.
    await db.execute(
        select(Restaurant.id).where(Restaurant.id == restaurant.id).with_for_update()
    )
    await db.execute(
        select(User.id).where(User.id == current_user.id).with_for_update()
    )
    pending_debts = await count_pending_debts(db, current_user.id)
    if pending_debts >= MAX_UNPAID_NO_SHOWS:
        raise HTTPException(
            status_code=403,
            detail=(
                "Tienes 3 citas sin asistir sin pagar. "
                "Liquida tus adeudos pendientes para volver a reservar."
            ),
        )

    appointments = await _day_appointments(db, restaurant.id, start_local.date())
    free_staff = []
    for person in ([staff] if staff else staff_list):
        busy = any(
            a.staff_id == person.id and _overlaps(start_local, end_local, a.start_at, a.end_at)
            for a in appointments if a.status in ACTIVE_STATUSES
        )
        if not busy:
            free_staff.append(person)
    if not free_staff:
        detail = (
            "Ese profesional ya no tiene libre ese horario. Elige otra hora u otro profesional."
            if staff
            else "Ese horario se acaba de ocupar. Elige otro horario disponible."
        )
        raise HTTPException(status_code=409, detail=detail)
    chosen = free_staff[0]

    service_address = (body.service_address or "").strip()
    service_lat = body.service_lat
    service_lng = body.service_lng
    if service.requires_address:
        if not service_address:
            raise HTTPException(
                status_code=400,
                detail="Escribe la dirección donde se dará el servicio.",
            )
        if service_lat is None or service_lng is None:
            try:
                results = await geocode_address(
                    service_address,
                    city="Santa Cruz de Juventino Rosas",
                    state="Guanajuato",
                )
            except Exception:
                results = []
            if not results:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "No pudimos ubicar esa dirección. Revisa la calle y el número "
                        "o usa el botón “Usar mi ubicación”."
                    ),
                )
            service_lat = float(results[0]["lat"])
            service_lng = float(results[0]["lng"])
        await ensure_coverage(
            db,
            service_lat,
            service_lng,
            message=(
                "El domicilio está fuera de nuestra zona: por ahora los servicios "
                "a domicilio solo se agendan dentro de Juventino Rosas."
            ),
        )
    else:
        service_address = ""
        service_lat = None
        service_lng = None

    if body.payment_mode in ("deposit", "full") and not (body.proof_url or "").strip():
        raise HTTPException(
            status_code=400,
            detail="Sube el comprobante de tu transferencia",
        )

    client_fee = Decimal(await get_setting_value(db, "APP_APPOINTMENT_CLIENT_FEE", "5.0"))
    guest_extra = Decimal("0.00")
    if current_user.is_guest:
        guest_extra = Decimal(
            await get_setting_value(db, "APP_GUEST_SERVICE_FEE", "1.0")
        )
        client_fee += guest_extra
    business_fee = Decimal(await get_setting_value(db, "APP_APPOINTMENT_BUSINESS_FEE", "5.0"))
    deposit_percent = Decimal(await get_setting_value(db, "APP_APPOINTMENT_DEPOSIT_PERCENT", "20"))
    plan = payment_plan(service.price, body.payment_mode, client_fee, business_fee, deposit_percent)
    appointment = Appointment(
        restaurant_id=restaurant.id,
        service_id=service.id,
        staff_id=chosen.id,
        client_user_id=current_user.id,
        client_name=body.client_name.strip(),
        client_phone=(body.client_phone or "").strip() or None,
        service_address=service_address or None,
        service_lat=service_lat,
        service_lng=service_lng,
        start_at=_utc(start_local),
        end_at=_utc(end_local),
        status="confirmed",
        price=service.price,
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
        receipt_status="pending" if body.payment_mode != "cash" else "none",
        proof_url=(body.proof_url or "").strip() or None,
        notes=(body.notes or "").strip() or None,
    )
    db.add(appointment)
    try:
        await db.flush()
        await assign_pending_debts(db, appointment)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Ese horario se acaba de ocupar. Elige otro horario disponible.",
        ) from exc
    await db.refresh(appointment)
    schedule_new_appointment(str(appointment.id))
    if appointment.payment_mode != "cash":
        schedule_validation(appointment.id)
    return _appointment_out(appointment, service.name, chosen.name)


@router.get("/{restaurant_id}/appointments", response_model=list[AppointmentOut])
async def list_appointments(
    restaurant_id: str,
    date_str: str | None = Query(default=None, alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    target = date.fromisoformat(date_str) if date_str else _today()
    rows = await _day_appointments(db, restaurant.id, target)
    services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
    staff = {str(s.id): s.name for s in await _staff(db, restaurant.id)}
    return [
        _appointment_out(
            a,
            services.get(str(a.service_id)),
            staff.get(str(a.staff_id)),
        )
        for a in sorted(rows, key=lambda x: x.start_at)
    ]


@router.patch("/{restaurant_id}/appointments/{appointment_id}", response_model=AppointmentOut)
async def update_appointment(
    restaurant_id: str,
    appointment_id: str,
    body: AppointmentStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    appointment = await db.get(Appointment, appointment_id)
    if not appointment or appointment.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    if appointment.status == body.status:
        services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
        staff = {str(s.id): s.name for s in await _staff(db, restaurant.id)}
        return _appointment_out(
            appointment,
            services.get(str(appointment.service_id)),
            staff.get(str(appointment.staff_id)),
        )
    if appointment.status not in ("pending", "confirmed"):
        raise HTTPException(status_code=400, detail="Esta cita ya está cerrada")
    if body.status == "completed":
        await complete_appointment(db, appointment)
    elif body.status == "no_show":
        await no_show_appointment(db, appointment)
    elif body.status == "cancelled":
        await cancel_appointment(db, appointment)
    appointment.status = body.status
    await db.commit()
    await db.refresh(appointment)
    if body.status == "cancelled":
        schedule_appointment_status(str(appointment.id), "cancelled")
    services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
    staff = {str(s.id): s.name for s in await _staff(db, restaurant.id)}
    return _appointment_out(
        appointment,
        services.get(str(appointment.service_id)),
        staff.get(str(appointment.staff_id)),
    )


@router.patch("/{restaurant_id}/appointments/{appointment_id}/staff", response_model=AppointmentOut)
async def reassign_appointment(
    restaurant_id: str,
    appointment_id: str,
    body: AppointmentReassign,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    appointment = await db.get(Appointment, appointment_id)
    if not appointment or appointment.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    if appointment.status not in ("pending", "confirmed"):
        raise HTTPException(status_code=400, detail="La cita ya está cerrada")
    staff_list = await _staff(db, restaurant.id, only_active=True)
    staff = next((s for s in staff_list if str(s.id) == str(body.staff_id)), None)
    if not staff:
        raise HTTPException(
            status_code=400,
            detail="Ese profesional ya no está disponible. Elige otro profesional.",
        )

    await db.execute(
        select(Restaurant.id).where(Restaurant.id == restaurant.id).with_for_update()
    )
    local_date = appointment.start_at.astimezone(LOCAL_TZ).date()
    day_rows = await _day_appointments(db, restaurant.id, local_date)
    busy = any(
        a.id != appointment.id
        and a.staff_id == staff.id
        and a.status in ACTIVE_STATUSES
        and _overlaps(appointment.start_at, appointment.end_at, a.start_at, a.end_at)
        for a in day_rows
    )
    if busy:
        raise HTTPException(
            status_code=409,
            detail="Ese profesional ya tiene otra cita en ese horario. Elige otro.",
        )

    appointment.staff_id = staff.id
    appointment.reassign_status = "pending"
    appointment.reassign_requested_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(appointment)
    schedule_reassign_request(str(appointment.id))
    services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
    return _appointment_out(
        appointment,
        services.get(str(appointment.service_id)),
        staff.name,
    )


@router.get("/my-appointments", response_model=list[AppointmentOut])
async def my_appointments(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rows = list((await db.execute(
        select(Appointment)
        .where(Appointment.client_user_id == current_user.id)
        .order_by(Appointment.start_at.desc())
        .limit(100)
    )).scalars().all())
    service_ids = {a.service_id for a in rows if a.service_id}
    staff_ids = {a.staff_id for a in rows if a.staff_id}
    restaurant_ids = {a.restaurant_id for a in rows if a.restaurant_id}
    services = {
        str(s.id): s.name for s in (await db.execute(
            select(BusinessService).where(BusinessService.id.in_(service_ids))
        )).scalars().all()
    } if service_ids else {}
    staff = {
        str(s.id): s.name for s in (await db.execute(
            select(BusinessStaff).where(BusinessStaff.id.in_(staff_ids))
        )).scalars().all()
    } if staff_ids else {}
    restaurants = {
        str(r.id): r.name for r in (await db.execute(
            select(Restaurant).where(Restaurant.id.in_(restaurant_ids))
        )).scalars().all()
    } if restaurant_ids else {}
    return [
        _appointment_out(
            a,
            services.get(str(a.service_id)),
            staff.get(str(a.staff_id)),
            restaurants.get(str(a.restaurant_id)),
        )
        for a in rows
    ]


@router.post(
    "/{restaurant_id}/appointments/{appointment_id}/reassign/accept",
    response_model=AppointmentOut,
)
async def accept_reassignment(
    restaurant_id: str,
    appointment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    appointment = await db.get(Appointment, appointment_id)
    if not appointment or appointment.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    if appointment.client_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes editar esta cita")
    if appointment.reassign_status != "pending":
        raise HTTPException(status_code=400, detail="No hay un cambio pendiente por confirmar")
    appointment.reassign_status = "accepted"
    appointment.reassign_requested_at = None
    await db.commit()
    await db.refresh(appointment)
    schedule_reassign_result(str(appointment.id), True)
    services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
    staff = {str(s.id): s.name for s in await _staff(db, restaurant.id)}
    return _appointment_out(
        appointment,
        services.get(str(appointment.service_id)),
        staff.get(str(appointment.staff_id)),
        restaurant.name,
    )


@router.post(
    "/{restaurant_id}/appointments/{appointment_id}/reassign/reject",
    response_model=AppointmentOut,
)
async def reject_reassignment(
    restaurant_id: str,
    appointment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    appointment = await db.get(Appointment, appointment_id)
    if not appointment or appointment.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    if appointment.client_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No puedes editar esta cita")
    if appointment.reassign_status != "pending":
        raise HTTPException(status_code=400, detail="No hay un cambio pendiente por confirmar")
    appointment.reassign_status = "rejected"
    appointment.reassign_requested_at = None
    await cancel_appointment(db, appointment)
    appointment.status = "cancelled"
    await db.commit()
    await db.refresh(appointment)
    schedule_reassign_result(str(appointment.id), False)
    services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
    staff = {str(s.id): s.name for s in await _staff(db, restaurant.id)}
    return _appointment_out(
        appointment,
        services.get(str(appointment.service_id)),
        staff.get(str(appointment.staff_id)),
        restaurant.name,
    )


@router.get("/{restaurant_id}/appointments/{appointment_id}", response_model=AppointmentOut)
async def get_appointment(
    restaurant_id: str,
    appointment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    appointment = await db.get(Appointment, appointment_id)
    if not appointment or appointment.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    can_manage = await have_role(db, restaurant.id, current_user, MANAGE_ROLES)
    if appointment.client_user_id != current_user.id and not can_manage:
        raise HTTPException(status_code=403, detail="No tienes acceso a esta cita")
    services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
    staff = {str(s.id): s.name for s in await _staff(db, restaurant.id)}
    return _appointment_out(
        appointment,
        services.get(str(appointment.service_id)),
        staff.get(str(appointment.staff_id)),
    )


@router.post("/{restaurant_id}/appointments/{appointment_id}/proof", response_model=AppointmentOut)
async def upload_appointment_proof(
    restaurant_id: str,
    appointment_id: str,
    body: AppointmentProof,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    appointment = await db.get(Appointment, appointment_id)
    if not appointment or appointment.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    if appointment.client_user_id != current_user.id and not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="No puedes editar esta cita")
    if appointment.payment_mode == "cash":
        raise HTTPException(status_code=400, detail="Esta cita se paga en efectivo")
    if appointment.payment_status in ("paid", "deposit_paid"):
        raise HTTPException(status_code=400, detail="Esta cita ya está pagada")
    appointment.proof_url = body.proof_url.strip()
    appointment.payment_status = "proof_review"
    appointment.receipt_status = "pending"
    appointment.payment_reference = None
    await db.commit()
    await db.refresh(appointment)
    schedule_validation(appointment.id)
    services = {str(s.id): s.name for s in await _services(db, restaurant.id)}
    staff = {str(s.id): s.name for s in await _staff(db, restaurant.id)}
    return _appointment_out(
        appointment,
        services.get(str(appointment.service_id)),
        staff.get(str(appointment.staff_id)),
    )


@router.get("/{restaurant_id}/balance")
async def get_business_balance(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    return await business_balance(db, restaurant.id)


@router.get("/{restaurant_id}/services", response_model=list[ServiceOut])
async def list_services(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    return [_service_out(s) for s in await _services(db, restaurant.id)]


@router.post("/{restaurant_id}/services", response_model=ServiceOut, status_code=201)
async def create_service(
    restaurant_id: str,
    body: ServiceIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    service = BusinessService(restaurant_id=restaurant.id, **body.model_dump())
    db.add(service)
    await db.commit()
    await db.refresh(service)
    return _service_out(service)


@router.patch("/{restaurant_id}/services/{service_id}", response_model=ServiceOut)
async def update_service(
    restaurant_id: str,
    service_id: str,
    body: ServiceUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    service = await db.get(BusinessService, service_id)
    if not service or service.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Servicio no encontrado")
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(service, key, value)
    await db.commit()
    await db.refresh(service)
    return _service_out(service)


@router.delete("/{restaurant_id}/services/{service_id}", status_code=204)
async def delete_service(
    restaurant_id: str,
    service_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    service = await db.get(BusinessService, service_id)
    if not service or service.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Servicio no encontrado")
    service.is_active = False
    await db.commit()


@router.get("/{restaurant_id}/staff", response_model=list[StaffOut])
async def list_staff(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    return [_staff_out(s) for s in await _staff(db, restaurant.id)]


@router.post("/{restaurant_id}/staff", response_model=StaffOut, status_code=201)
async def create_staff(
    restaurant_id: str,
    body: StaffIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    staff = BusinessStaff(restaurant_id=restaurant.id, **body.model_dump())
    db.add(staff)
    await db.commit()
    await db.refresh(staff)
    return _staff_out(staff)


@router.patch("/{restaurant_id}/staff/{staff_id}", response_model=StaffOut)
async def update_staff(
    restaurant_id: str,
    staff_id: str,
    body: StaffUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    staff = await db.get(BusinessStaff, staff_id)
    if not staff or staff.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Profesional no encontrado")
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(staff, key, value)
    await db.commit()
    await db.refresh(staff)
    return _staff_out(staff)


@router.delete("/{restaurant_id}/staff/{staff_id}", status_code=204)
async def delete_staff(
    restaurant_id: str,
    staff_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    staff = await db.get(BusinessStaff, staff_id)
    if not staff or staff.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Profesional no encontrado")
    staff.is_active = False
    await db.commit()


@router.patch("/{restaurant_id}/settings")
async def update_agenda_settings(
    restaurant_id: str,
    body: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await _restaurant(db, restaurant_id)
    await _manage(db, restaurant, current_user)
    if "appointments_enabled" in body:
        restaurant.appointments_enabled = bool(body["appointments_enabled"])
    await db.commit()
    return {"appointments_enabled": bool(restaurant.appointments_enabled)}
