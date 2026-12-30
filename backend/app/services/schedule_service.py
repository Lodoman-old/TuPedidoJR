"""Opening-hours logic for businesses.

A business can define a weekly schedule. Without rows it is shown as not
available (except rentals, which work by date and item availability). The
manual ``Restaurant.is_open`` switch can always force the business closed.
"""
import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.restaurant import Restaurant
from app.models.restaurant_closure import RestaurantClosure
from app.models.restaurant_schedule import RestaurantSchedule
from app.services.order_service import get_setting_value

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "America/Mexico_City"
WEEKDAY_LABELS = [
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
]


def _to_time(value) -> time:
    if isinstance(value, time):
        return value
    return time.fromisoformat(str(value))


def _format_time(value) -> str:
    return _to_time(value).strftime("%H:%M")


def _in_range(moment: time, start: time, end: time) -> bool:
    if start == end:
        return True
    if start < end:
        return start <= moment <= end
    # Overnight shift, e.g. 20:00-02:00.
    return moment >= start or moment <= end


def current_shift(
    schedules: list[RestaurantSchedule], now: datetime
) -> dict | None:
    """Turno vigente con su apertura y cierre reales.

    Considera los horarios que cruzan la medianoche. Un horario 00:00-00:00
    se interpreta como abierto 24 horas.
    """
    today = now.weekday()
    current = now.time()

    for row in schedules:
        if row.day_of_week != today or row.is_closed:
            continue
        start, end = _to_time(row.open_time), _to_time(row.close_time)
        if start == end:
            open_at = datetime.combine(now.date(), start, tzinfo=now.tzinfo)
            close_at = open_at + timedelta(days=1)
            return {
                "open_at": open_at,
                "close_at": close_at,
                "is_overnight": True,
            }
        if start < end and start <= current <= end:
            return {
                "open_at": datetime.combine(now.date(), start, tzinfo=now.tzinfo),
                "close_at": datetime.combine(now.date(), end, tzinfo=now.tzinfo),
                "is_overnight": False,
            }
        if start > end and current >= start:
            return {
                "open_at": datetime.combine(now.date(), start, tzinfo=now.tzinfo),
                "close_at": datetime.combine(
                    now.date() + timedelta(days=1), end, tzinfo=now.tzinfo
                ),
                "is_overnight": True,
            }

    yesterday = (today - 1) % 7
    for row in schedules:
        if row.day_of_week != yesterday or row.is_closed:
            continue
        start, end = _to_time(row.open_time), _to_time(row.close_time)
        if start > end and current <= end:
            return {
                "open_at": datetime.combine(
                    now.date() - timedelta(days=1), start, tzinfo=now.tzinfo
                ),
                "close_at": datetime.combine(now.date(), end, tzinfo=now.tzinfo),
                "is_overnight": True,
            }
    return None


async def minutes_to_close(
    db: AsyncSession,
    restaurant: Restaurant,
    now: datetime | None = None,
) -> int | None:
    """Minutos hasta el cierre del turno vigente, o None si no hay horario."""
    schedules = await get_schedules(db, restaurant.id)
    if not schedules:
        return None
    tz = await get_timezone(db)
    now = now.astimezone(tz) if now else datetime.now(tz)
    shift = current_shift(schedules, now)
    if shift is None:
        return None
    seconds = (shift["close_at"] - now).total_seconds()
    return max(int(seconds // 60), 0)


def closure_message(closure: RestaurantClosure, today: date) -> str:
    reason = (closure.reason or "vacaciones").strip() or "vacaciones"
    if closure.end_date <= today:
        return f"Cerrado por {reason}. Vuelve mañana."
    return f"Cerrado por {reason} hasta el {closure.end_date.strftime('%d/%m')}."


def active_closure(
    closures: list[RestaurantClosure] | None, target_date: date
) -> RestaurantClosure | None:
    for closure in closures or []:
        if closure.start_date <= target_date <= closure.end_date:
            return closure
    return None


async def get_closures(
    db: AsyncSession,
    restaurant_id,
    *,
    include_past: bool = False,
) -> list[RestaurantClosure]:
    query = select(RestaurantClosure).where(
        RestaurantClosure.restaurant_id == restaurant_id
    )
    if not include_past:
        today = await local_today(db)
        query = query.where(RestaurantClosure.end_date >= today)
    query = query.order_by(
        RestaurantClosure.start_date, RestaurantClosure.end_date
    )
    return list((await db.execute(query)).scalars().all())


async def schedule_state_at(
    db: AsyncSession,
    restaurant: Restaurant,
    target: datetime,
) -> dict:
    """Evalúa si una fecha/hora programada cae dentro del horario."""
    tz = await get_timezone(db)
    if target.tzinfo is None:
        local_target = target.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
    else:
        local_target = target.astimezone(tz)
    closure_rows = (
        await db.execute(
            select(RestaurantClosure).where(
                RestaurantClosure.restaurant_id == restaurant.id,
                RestaurantClosure.start_date <= local_target.date(),
                RestaurantClosure.end_date >= local_target.date(),
            )
        )
    ).scalars().all()
    closure = active_closure(list(closure_rows), local_target.date())
    if closure:
        return {
            "has_schedule": True,
            "is_open": False,
            "message": closure_message(closure, local_target.date()),
        }
    schedules = await get_schedules(db, restaurant.id)
    if not schedules:
        return {
            "has_schedule": False,
            "is_open": None,
            "message": "El negocio no tiene horario configurado.",
        }
    state = _evaluate(schedules, local_target)
    return {
        "has_schedule": True,
        "is_open": bool(state["is_open"]),
        "message": state["message"],
    }


def _evaluate(schedules: list[RestaurantSchedule], now: datetime) -> dict:
    """Pure evaluation of a weekly schedule at ``now``."""
    if not schedules:
        return {"is_open": None, "message": "", "next_open": None, "next_open_offset": None}

    today = now.weekday()
    current = now.time()

    for row in schedules:
        if row.day_of_week != today or row.is_closed:
            continue
        start, end = _to_time(row.open_time), _to_time(row.close_time)
        if _in_range(current, start, end):
            return {
                "is_open": True,
                "message": f"Abierto ahora, cierra a las {_format_time(row.close_time)}",
                "next_open": None,
                "next_open_offset": None,
            }

    # Overnight shift that started yesterday.
    yesterday = (today - 1) % 7
    for row in schedules:
        if row.day_of_week != yesterday or row.is_closed:
            continue
        start, end = _to_time(row.open_time), _to_time(row.close_time)
        if start > end and current <= end:
            return {
                "is_open": True,
                "message": f"Abierto ahora, cierra a las {_format_time(row.close_time)}",
                "next_open": None,
                "next_open_offset": None,
            }

    next_open = None
    next_label = None
    next_offset = None
    for offset in range(0, 8):
        day = (today + offset) % 7
        day_rows = [
            row for row in schedules
            if row.day_of_week == day and not row.is_closed
        ]
        if not day_rows:
            continue
        for row in sorted(day_rows, key=lambda r: _to_time(r.open_time)):
            start = _to_time(row.open_time)
            if offset == 0 and start <= current:
                continue
            next_open = start
            next_offset = offset
            next_label = "hoy" if offset == 0 else ("mañana" if offset == 1 else WEEKDAY_LABELS[day])
            break
        if next_open is not None:
            break

    if next_open is not None:
        message = f"Cerrado. Abre {next_label} a las {next_open.strftime('%H:%M')}"
    else:
        message = "Cerrado. Sin horario configurado"
    return {
        "is_open": False,
        "message": message,
        "next_open": next_open,
        "next_open_offset": next_offset,
    }


async def get_schedules(db: AsyncSession, restaurant_id) -> list[RestaurantSchedule]:
    result = await db.execute(
        select(RestaurantSchedule)
        .where(RestaurantSchedule.restaurant_id == restaurant_id)
        .order_by(RestaurantSchedule.day_of_week, RestaurantSchedule.open_time)
    )
    return list(result.scalars().all())


async def get_timezone(db: AsyncSession) -> ZoneInfo:
    name = (await get_setting_value(db, "RESTAURANT_TIMEZONE", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE).strip()
    try:
        return ZoneInfo(name)
    except Exception:
        logger.warning("Zona horaria inválida %r, usando %s", name, DEFAULT_TIMEZONE)
        return ZoneInfo(DEFAULT_TIMEZONE)


async def local_now(db: AsyncSession) -> datetime:
    """Hora actual en la zona configurada (México por defecto)."""
    return datetime.now(await get_timezone(db))


async def local_today(db: AsyncSession) -> date:
    """Fecha de hoy en la zona configurada, no en UTC."""
    return (await local_now(db)).date()


def _today_hours(schedules: list[RestaurantSchedule], now: datetime) -> list[dict]:
    result = []
    for row in schedules:
        if row.day_of_week != now.weekday():
            continue
        result.append({
            "open": _format_time(row.open_time),
            "close": _format_time(row.close_time),
            "is_closed": bool(row.is_closed),
        })
    return result


def _as_utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _localize(moment: datetime | None, tz: ZoneInfo) -> datetime:
    if moment is None:
        return datetime.now(tz)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=tz)
    return moment.astimezone(tz)


def _pause_message(until_local: datetime | None, now_local: datetime) -> str:
    if until_local is None:
        return "Ventas pausadas temporalmente. Vuelve pronto."
    if until_local.date() == now_local.date():
        day_label = "hoy"
    elif until_local.date() == now_local.date() + timedelta(days=1):
        day_label = "mañana"
    else:
        day_label = f"el {until_local.strftime('%d/%m')}"
    return (
        "Ventas pausadas temporalmente. Vuelve a recibir pedidos "
        f"{day_label} a las {until_local.strftime('%H:%M')}."
    )


def sales_pause_state_from_values(
    paused_at: datetime | None,
    paused_until: datetime | None,
    reason: str | None,
    now_local: datetime,
    tz: ZoneInfo,
) -> dict:
    """Evalúa la pausa temporal de ventas.

    ``paused_at`` marca que hay una pausa; si ``paused_until`` ya pasó, la
    pausa se considera terminada automáticamente. ``paused_until`` nulo con
    ``paused_at`` presente significa pausa hasta reactivación manual.
    """
    if paused_at is None:
        return {
            "sales_paused": False,
            "sales_paused_until": None,
            "sales_pause_reason": None,
            "message": "",
        }
    now_utc = _as_utc(now_local)
    until_utc = _as_utc(paused_until)
    if until_utc is not None and until_utc <= now_utc:
        return {
            "sales_paused": False,
            "sales_paused_until": None,
            "sales_pause_reason": None,
            "message": "",
        }
    until_local = until_utc.astimezone(tz) if until_utc is not None else None
    return {
        "sales_paused": True,
        "sales_paused_until": until_local,
        "sales_pause_reason": reason,
        "message": _pause_message(until_local, now_local),
    }


def _pause_fields(state: dict) -> dict:
    return {
        "sales_paused": bool(state.get("sales_paused")),
        "sales_paused_until": state.get("sales_paused_until"),
        "sales_pause_reason": state.get("sales_pause_reason"),
    }


async def sales_pause_status(
    db: AsyncSession,
    restaurant: Restaurant,
    now: datetime | None = None,
) -> dict:
    tz = await get_timezone(db)
    now_local = _localize(now, tz)
    return sales_pause_state_from_values(
        getattr(restaurant, "sales_paused_at", None),
        getattr(restaurant, "sales_paused_until", None),
        getattr(restaurant, "sales_pause_reason", None),
        now_local,
        tz,
    )


async def restaurant_open_state(
    db: AsyncSession,
    restaurant: Restaurant,
    now: datetime | None = None,
    schedules: list[RestaurantSchedule] | None = None,
) -> dict:
    """Return the effective opening state of a restaurant.

    Keys: ``is_open_now``, ``message``, ``today_hours``, ``has_schedule``,
    ``next_open_at``, ``sales_paused``, ``sales_paused_until``,
    ``sales_pause_reason``.
    """
    if schedules is None:
        schedules = await get_schedules(db, restaurant.id)

    tz = await get_timezone(db)
    now = _localize(now, tz)
    pause = sales_pause_state_from_values(
        getattr(restaurant, "sales_paused_at", None),
        getattr(restaurant, "sales_paused_until", None),
        getattr(restaurant, "sales_pause_reason", None),
        now,
        tz,
    )

    if pause["sales_paused"]:
        return {
            "is_open_now": False,
            "message": pause["message"],
            "today_hours": _today_hours(schedules, now),
            "has_schedule": bool(schedules),
            "next_open_at": None,
            **_pause_fields(pause),
        }

    closure_rows = (
        await db.execute(
            select(RestaurantClosure).where(
                RestaurantClosure.restaurant_id == restaurant.id,
                RestaurantClosure.start_date <= now.date(),
                RestaurantClosure.end_date >= now.date(),
            )
        )
    ).scalars().all()
    closure = active_closure(list(closure_rows), now.date())
    if closure:
        return {
            "is_open_now": False,
            "message": closure_message(closure, now.date()),
            "today_hours": _today_hours(schedules, now),
            "has_schedule": bool(schedules),
            "next_open_at": None,
            "closure_active": True,
            "closure_reason": closure.reason,
            "closure_until": closure.end_date.isoformat(),
            **_pause_fields(pause),
        }

    if not restaurant.is_open:
        return {
            "is_open_now": False,
            "message": "El negocio no está recibiendo pedidos en este momento",
            "today_hours": _today_hours(schedules, now),
            "has_schedule": bool(schedules),
            "next_open_at": None,
            **_pause_fields(pause),
        }

    if not schedules:
        # Las rentas trabajan por fecha y disponibilidad del artículo, no por
        # horario de atención. Los demás giros no deben aparecer disponibles
        # hasta publicar su horario.
        if restaurant.business_type == "rental":
            return {
                "is_open_now": True,
                "message": "Disponible para reservar",
                "today_hours": [],
                "has_schedule": False,
                "next_open_at": None,
                **_pause_fields(pause),
            }
        return {
            "is_open_now": False,
            "message": "El negocio todavía no publica su horario de atención",
            "today_hours": [],
            "has_schedule": False,
            "next_open_at": None,
            **_pause_fields(pause),
        }

    state = _evaluate(schedules, now)
    next_open_at = None
    if state["next_open"] is not None and state["next_open_offset"] is not None:
        date = now.date() + timedelta(days=state["next_open_offset"])
        next_open_at = datetime.combine(date, state["next_open"], tzinfo=tz)

    return {
        "is_open_now": bool(state["is_open"]),
        "message": state["message"],
        "today_hours": _today_hours(schedules, now),
        "has_schedule": True,
        "next_open_at": next_open_at.isoformat() if next_open_at else None,
        **_pause_fields(pause),
    }


async def open_state_map(db: AsyncSession, restaurant_ids: list) -> dict:
    """Bulk evaluation used by restaurant listings (avoids N+1 queries)."""
    if not restaurant_ids:
        return {}
    result = await db.execute(
        select(RestaurantSchedule)
        .where(RestaurantSchedule.restaurant_id.in_(restaurant_ids))
        .order_by(RestaurantSchedule.day_of_week, RestaurantSchedule.open_time)
    )
    grouped: dict = {}
    for row in result.scalars().all():
        grouped.setdefault(row.restaurant_id, []).append(row)
    pause_rows = await db.execute(
        select(
            Restaurant.id,
            Restaurant.sales_paused_at,
            Restaurant.sales_paused_until,
            Restaurant.sales_pause_reason,
        ).where(Restaurant.id.in_(restaurant_ids))
    )
    pause_meta = {row.id: row for row in pause_rows.all()}

    tz = await get_timezone(db)
    now = datetime.now(tz)
    closure_rows = (
        await db.execute(
            select(RestaurantClosure)
            .where(
                RestaurantClosure.restaurant_id.in_(restaurant_ids),
                RestaurantClosure.start_date <= now.date(),
                RestaurantClosure.end_date >= now.date(),
            )
            .order_by(RestaurantClosure.end_date)
        )
    ).scalars().all()
    closures_by_restaurant: dict = {}
    for closure in closure_rows:
        closures_by_restaurant.setdefault(closure.restaurant_id, closure)
    states = {}
    for rid in restaurant_ids:
        schedules = grouped.get(rid, [])
        meta = pause_meta.get(rid)
        pause = sales_pause_state_from_values(
            meta.sales_paused_at if meta else None,
            meta.sales_paused_until if meta else None,
            meta.sales_pause_reason if meta else None,
            now,
            tz,
        )
        if pause["sales_paused"]:
            states[rid] = {
                "is_open_now": False,
                "message": pause["message"],
                "today_hours": _today_hours(schedules, now),
                "has_schedule": bool(schedules),
                "next_open_at": None,
                **_pause_fields(pause),
            }
            continue
        closure = closures_by_restaurant.get(rid)
        if closure:
            states[rid] = {
                "is_open_now": False,
                "message": closure_message(closure, now.date()),
                "today_hours": _today_hours(schedules, now),
                "has_schedule": bool(schedules),
                "next_open_at": None,
                "closure_active": True,
                "closure_reason": closure.reason,
                "closure_until": closure.end_date.isoformat(),
                **_pause_fields(pause),
            }
            continue
        if not schedules:
            states[rid] = {
                "is_open_now": None,
                "message": "",
                "today_hours": [],
                "has_schedule": False,
                "next_open_at": None,
                **_pause_fields(pause),
            }
            continue
        state = _evaluate(schedules, now)
        states[rid] = {
            "is_open_now": bool(state["is_open"]),
            "message": state["message"],
            "today_hours": _today_hours(schedules, now),
            "has_schedule": True,
            "next_open_at": None,
            **_pause_fields(pause),
        }
    return states
