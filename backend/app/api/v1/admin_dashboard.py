"""Live operations dashboard for the superuser."""
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.core.security import hash_password
from app.db.session import get_db
from app.models.cash_advance import CashAdvance
from app.models.delivery_person import DeliveryPerson
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User
from app.services import courier_availability, delivery_ops_service, phone_verification_service
from app.services.audit_service import log_action
from app.services.email_service import send_courier_welcome
from app.services.schedule_service import get_timezone, open_state_map

router = APIRouter()

ACTIVE_STATUSES = ["pending", "confirmed", "awaiting_courier", "preparing", "ready", "in_delivery", "picked_up"]
STATUS_LABELS = {
    "pending": "Pendiente",
    "confirmed": "Confirmado",
    "awaiting_courier": "Esperando repartidor",
    "preparing": "Preparando",
    "ready": "Listo",
    "in_delivery": "En reparto",
    "picked_up": "Recogido",
    "delivered": "Entregado",
    "cancelled": "Cancelado",
}


def _money(value) -> str:
    return f"{float(value or 0):.2f}"


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Identificador inválido") from exc


@router.get("/delivery-radius")
async def delivery_radius(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    from app.services.order_service import get_setting_value

    raw = await get_setting_value(db, "DELIVERY_FREE_RADIUS_KM", "6")
    try:
        radius_m = int(float(raw) * 1000)
    except (TypeError, ValueError):
        radius_m = 6000

    rows = await db.execute(
        text("""
            SELECT id, name, business_type, delivery_mode, delivery_enabled,
                   ST_Y(location::geometry) AS lat, ST_X(location::geometry) AS lng
            FROM restaurants
            WHERE status = 'active' AND location IS NOT NULL
            ORDER BY name
        """)
    )
    centers = []
    excluded = []
    for row in rows.mappings().all():
        item = {
            "id": str(row["id"]),
            "name": row["name"],
            "business_type": row["business_type"],
            "delivery_mode": row["delivery_mode"],
            "lat": float(row["lat"]),
            "lng": float(row["lng"]),
        }
        if row["delivery_enabled"] and row["delivery_mode"] == "platform":
            centers.append(item)
        else:
            excluded.append(item)
    return {"radius_m": radius_m, "centers": centers, "excluded_centers": excluded}


@router.get("/couriers/locations")
async def courier_locations(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    result = await db.execute(
        text("""
            SELECT
                dp.id, u.name, u.email, u.phone, u.phone_verified, u.is_active, u.created_at AS registered_at,
                dp.is_available, dp.current_order_id,
                dp.vehicle_type, dp.payout_method,
                dp.bank_name, dp.bank_account_holder, dp.bank_clabe,
                dp.is_mandadero, dp.delivery_bonus_per_order,
                dp.rating, dp.total_deliveries, dp.pending_platform_debt,
                dp.pending_platform_credit,
                ST_Y(dp.current_location::geometry) AS lat,
                ST_X(dp.current_location::geometry) AS lng,
                dp.updated_at,
                (
                    (SELECT count(*) FROM orders o WHERE o.delivery_person_id = dp.id)
                    + (SELECT count(*) FROM shipments s WHERE s.delivery_person_id = dp.id)
                    + (SELECT count(*) FROM delivery_payouts p WHERE p.delivery_person_id = dp.id)
                    + (SELECT count(*) FROM cash_advances ca WHERE ca.delivery_person_id = dp.id)
                    + (SELECT count(*) FROM delivery_incidents di WHERE di.courier_id = dp.id)
                ) AS history_count
            FROM delivery_persons dp
            JOIN users u ON u.id = dp.user_id
            ORDER BY u.is_active DESC, u.name
        """)
    )
    rows = []
    for row in result.mappings().all():
        rows.append({
            "id": str(row["id"]),
            "name": row["name"] or row["email"],
            "email": row["email"],
            "phone": row["phone"],
            "phone_verified": bool(row["phone_verified"]),
            "is_active": bool(row["is_active"]),
            "registered_at": row["registered_at"].isoformat() if row["registered_at"] else None,
            "is_available": bool(row["is_available"]),
            "current_order_id": str(row["current_order_id"]) if row["current_order_id"] else None,
            "vehicle_type": row["vehicle_type"],
            "payout_method": row["payout_method"],
            "bank_name": row["bank_name"],
            "bank_account_holder": row["bank_account_holder"],
            "bank_clabe": row["bank_clabe"],
            "is_mandadero": bool(row["is_mandadero"]),
            "delivery_bonus_per_order": str(row["delivery_bonus_per_order"] or 0),
            "rating": str(row["rating"] or 0),
            "total_deliveries": int(row["total_deliveries"] or 0),
            "pending_platform_debt": str(row["pending_platform_debt"] or 0),
            "pending_platform_credit": str(row["pending_platform_credit"] or 0),
            "history_count": int(row["history_count"] or 0),
            "lat": float(row["lat"]) if row["lat"] is not None else None,
            "lng": float(row["lng"]) if row["lng"] is not None else None,
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
        })
    return rows


@router.get("/couriers/{dp_id}/phone-verification")
async def courier_phone_verification(
    dp_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    dp = await db.get(DeliveryPerson, _uuid(dp_id))
    if not dp:
        raise HTTPException(status_code=404, detail="Repartidor no encontrado")
    user = await db.get(User, dp.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Cuenta del repartidor no encontrada")
    if not (user.phone or "").strip():
        raise HTTPException(
            status_code=400, detail="El repartidor no tiene teléfono registrado"
        )
    url = await phone_verification_service.make_link(db, user)
    return {
        "name": user.name,
        "phone": user.phone,
        "verified": bool(user.phone_verified),
        "url": url,
    }


@router.get("/dashboard")
async def admin_dashboard(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    tz = await get_timezone(db)
    now = datetime.now(tz)
    start_today = datetime.combine(now.date(), time.min, tzinfo=tz).astimezone(timezone.utc)

    active_result = await db.execute(
        select(Order.status, func.count(Order.id))
        .where(Order.status.in_(ACTIVE_STATUSES))
        .group_by(Order.status)
    )
    by_status = {status: int(count) for status, count in active_result.all()}
    active_total = sum(by_status.values())

    today_result = await db.execute(
        select(Order).where(Order.placed_at >= start_today)
    )
    today_orders = list(today_result.scalars().all())
    delivered_today = [o for o in today_orders if o.status == "delivered"]
    today_sales = sum((o.total or Decimal("0")) for o in delivered_today)
    today_subtotal = sum((o.subtotal or Decimal("0")) for o in delivered_today)
    today_commission = sum((o.platform_commission or Decimal("0")) for o in delivered_today)
    today_tips = sum((o.tip_amount or Decimal("0")) for o in delivered_today)

    restaurants_result = await db.execute(select(Restaurant))
    restaurants = list(restaurants_result.scalars().all())
    states = await open_state_map(db, [r.id for r in restaurants])
    open_restaurants = 0
    for restaurant in restaurants:
        state = states.get(restaurant.id)
        if state and state.get("sales_paused"):
            continue
        if state and state["has_schedule"] and restaurant.is_open:
            open_restaurants += 1 if state["is_open_now"] else 0
        elif restaurant.is_open:
            open_restaurants += 1

    couriers_result = await db.execute(select(DeliveryPerson))
    couriers = list(couriers_result.scalars().all())

    transfers_result = await db.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.total), 0))
        .where(
            Order.payment_method == "transfer",
            Order.payment_status.in_(["pending", "in_process"]),
            Order.status != "cancelled",
        )
    )
    transfers_count, transfers_amount = transfers_result.one()

    advances_result = await db.execute(
        select(func.count(CashAdvance.id), func.coalesce(func.sum(CashAdvance.amount), 0))
        .where(CashAdvance.status == "pending")
    )
    advances_count, advances_amount = advances_result.one()

    now_utc = datetime.now(timezone.utc)
    pending_alert_result = await db.execute(
        select(Order)
        .where(
            Order.status == "pending",
            Order.placed_at < now_utc - timedelta(minutes=10),
        )
        .order_by(Order.placed_at.asc())
        .limit(20)
    )
    late_preparing_result = await db.execute(
        select(Order)
        .where(
            Order.status.in_(["preparing", "ready"]),
            Order.placed_at < now_utc - timedelta(minutes=45),
        )
        .order_by(Order.placed_at.asc())
        .limit(20)
    )

    def _alert(order: Order) -> dict:
        return {
            "id": str(order.id),
            "status": order.status,
            "status_label": STATUS_LABELS.get(order.status, order.status),
            "total": _money(order.total),
            "placed_at": order.placed_at.isoformat() if order.placed_at else None,
            "minutes": int((now_utc - order.placed_at).total_seconds() // 60) if order.placed_at else 0,
        }

    recent_result = await db.execute(
        select(Order).order_by(Order.placed_at.desc()).limit(15)
    )
    courier_alerts = await delivery_ops_service.courier_alert_rows(db)
    available_courier_list = await courier_availability.available_couriers(db)
    recent_orders = [
        {
            "id": str(o.id),
            "status": o.status,
            "status_label": STATUS_LABELS.get(o.status, o.status),
            "total": _money(o.total),
            "payment_method": o.payment_method,
            "placed_at": o.placed_at.isoformat() if o.placed_at else None,
            "scheduled_for": o.scheduled_for.isoformat() if o.scheduled_for else None,
        }
        for o in recent_result.scalars().all()
    ]

    return {
        "now": now.isoformat(),
        "active": {
            "total": active_total,
            "by_status": [
                {"status": status, "label": STATUS_LABELS.get(status, status), "count": by_status.get(status, 0)}
                for status in ACTIVE_STATUSES
            ],
        },
        "today": {
            "orders": len(today_orders),
            "delivered": len(delivered_today),
            "sales": _money(today_sales),
            "subtotal": _money(today_subtotal),
            "commission": _money(today_commission),
            "tips": _money(today_tips),
        },
        "restaurants": {
            "total": len(restaurants),
            "open": open_restaurants,
        },
        "couriers": {
            "total": len(couriers),
            "available": len(available_courier_list),
        },
        "transfers": {
            "count": int(transfers_count or 0),
            "amount": _money(transfers_amount),
        },
        "advances": {
            "count": int(advances_count or 0),
            "amount": _money(advances_amount),
        },
        "alerts": {
            "pending_10min": [_alert(o) for o in pending_alert_result.scalars().all()],
            "late_preparing": [_alert(o) for o in late_preparing_result.scalars().all()],
            "courier": courier_alerts,
        },
        "available_couriers": available_courier_list,
        "recent_orders": recent_orders,
    }

class CourierCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=20)
    password: str = Field(..., min_length=8, max_length=128)
    vehicle_type: str = Field(default="motorcycle", pattern="^(bike|scooter|motorcycle|car)$")
    payout_method: str = Field(default="cash", pattern="^(cash|transfer)$")
    bank_name: str | None = Field(default=None, max_length=100)
    bank_account_holder: str | None = Field(default=None, max_length=150)
    bank_clabe: str | None = Field(default=None, max_length=30)
    is_mandadero: bool = False
    delivery_bonus_per_order: Decimal = Decimal("0")


@router.post("/couriers", status_code=201)
async def create_courier(
    body: CourierCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    existing = await db.scalar(
        select(User).where(func.lower(User.email) == body.email.strip().lower())
    )
    if existing:
        raise HTTPException(status_code=400, detail="Ya existe una cuenta con ese correo")

    clabe = "".join(ch for ch in (body.bank_clabe or "") if ch.isdigit())
    if body.payout_method == "transfer":
        if not (body.bank_name or "").strip() or not (body.bank_account_holder or "").strip():
            raise HTTPException(
                status_code=400,
                detail="Para pago por transferencia indica banco y titular",
            )
        if len(clabe) != 18:
            raise HTTPException(status_code=400, detail="La CLABE debe tener 18 dígitos")

    if not (body.phone or "").strip():
        raise HTTPException(
            status_code=400,
            detail="El teléfono del repartidor es obligatorio",
        )

    user = User(
        name=body.name.strip(),
        email=body.email.strip().lower(),
        phone=(body.phone or "").strip() or None,
        password_hash=hash_password(body.password),
        referral_code=uuid.uuid4().hex[:8].upper(),
        email_verified=True,
    )
    db.add(user)
    await db.flush()

    courier = DeliveryPerson(
        user_id=user.id,
        vehicle_type=body.vehicle_type,
        is_available=True,
        payout_method=body.payout_method,
        bank_name=(body.bank_name or "").strip() or None,
        bank_account_holder=(body.bank_account_holder or "").strip() or None,
        bank_clabe=clabe or None,
        is_mandadero=body.is_mandadero,
        delivery_bonus_per_order=body.delivery_bonus_per_order or Decimal("0"),
    )
    db.add(courier)
    await db.flush()
    await log_action(
        db, current_user.id, "courier.create", "delivery_person", courier.id,
        {"name": user.name, "email": user.email},
    )
    await db.commit()
    await db.refresh(courier)
    try:
        await send_courier_welcome(db, user.email, user.name)
    except Exception:
        pass
    return {
        "id": str(courier.id),
        "user_id": str(user.id),
        "name": user.name,
        "email": user.email,
        "phone": user.phone,
        "vehicle_type": courier.vehicle_type,
    }


class CourierUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=20)
    password: str | None = Field(default=None, min_length=8, max_length=128)
    vehicle_type: str | None = Field(default=None, pattern="^(bike|scooter|motorcycle|car)$")
    payout_method: str | None = Field(default=None, pattern="^(cash|transfer)$")
    bank_name: str | None = Field(default=None, max_length=100)
    bank_account_holder: str | None = Field(default=None, max_length=150)
    bank_clabe: str | None = Field(default=None, max_length=30)
    is_mandadero: bool | None = None
    delivery_bonus_per_order: Decimal | None = Field(default=None, ge=0)
    is_active: bool | None = None


@router.patch("/couriers/{dp_id}")
async def update_courier(
    dp_id: str,
    body: CourierUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    dp = await db.get(DeliveryPerson, _uuid(dp_id))
    if not dp:
        raise HTTPException(status_code=404, detail="Repartidor no encontrado")
    user = await db.get(User, dp.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Cuenta del repartidor no encontrada")

    if body.email is not None:
        email = body.email.strip().lower()
        existing = await db.scalar(
            select(User).where(func.lower(User.email) == email, User.id != user.id)
        )
        if existing:
            raise HTTPException(status_code=400, detail="Ya existe una cuenta con ese correo")
        user.email = email
    if body.name is not None:
        user.name = body.name.strip()
    if body.phone is not None:
        new_phone = body.phone.strip() or None
        if new_phone != (user.phone or None):
            from app.services.phone_service import phone_in_use

            other = await phone_in_use(db, new_phone, exclude_user_id=user.id)
            if other:
                raise HTTPException(
                    status_code=400,
                    detail="Ese teléfono ya está registrado en otra cuenta",
                )
            user.phone = new_phone
            user.phone_verified = False
            user.phone_verified_at = None
    if body.password:
        user.password_hash = hash_password(body.password)
    if body.vehicle_type is not None:
        dp.vehicle_type = body.vehicle_type
    if body.payout_method is not None:
        dp.payout_method = body.payout_method
    if body.bank_name is not None:
        dp.bank_name = body.bank_name.strip() or None
    if body.bank_account_holder is not None:
        dp.bank_account_holder = body.bank_account_holder.strip() or None
    if body.bank_clabe is not None:
        clabe = "".join(ch for ch in body.bank_clabe if ch.isdigit())
        dp.bank_clabe = clabe or None
    if body.is_mandadero is not None:
        dp.is_mandadero = body.is_mandadero
    if body.delivery_bonus_per_order is not None:
        dp.delivery_bonus_per_order = body.delivery_bonus_per_order
    if body.is_active is not None:
        if body.is_active is False:
            from app.services.courier_limits import active_service_count

            active = await active_service_count(db, dp.id)
            if active > 0:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Tiene {active} servicio(s) activo(s). "
                        "Espera a que termine o reasigna el pedido antes de darlo de baja."
                    ),
                )
        user.is_active = body.is_active
        if not body.is_active:
            dp.is_available = False

    touches_bank = any(
        value is not None
        for value in (
            body.payout_method,
            body.bank_name,
            body.bank_account_holder,
            body.bank_clabe,
        )
    )
    if dp.payout_method == "transfer" and touches_bank:
        clabe = "".join(ch for ch in (dp.bank_clabe or "") if ch.isdigit())
        if not (dp.bank_name or "").strip() or not (dp.bank_account_holder or "").strip():
            raise HTTPException(
                status_code=400,
                detail="Para pago por transferencia indica banco y titular",
            )
        if len(clabe) != 18:
            raise HTTPException(status_code=400, detail="La CLABE debe tener 18 dígitos")

    await log_action(
        db, current_user.id, "courier.update", "delivery_person", dp.id,
        {"name": user.name, "email": user.email, "is_active": user.is_active},
    )
    await db.commit()
    await db.refresh(dp)
    await db.refresh(user)
    return {
        "id": str(dp.id),
        "user_id": str(user.id),
        "name": user.name,
        "email": user.email,
        "phone": user.phone,
        "vehicle_type": dp.vehicle_type,
        "payout_method": dp.payout_method,
        "is_mandadero": bool(dp.is_mandadero),
        "delivery_bonus_per_order": _money(dp.delivery_bonus_per_order),
        "is_active": bool(user.is_active),
    }


@router.delete("/couriers/{dp_id}")
async def delete_courier(
    dp_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    dp = await db.get(DeliveryPerson, _uuid(dp_id))
    if not dp:
        raise HTTPException(status_code=404, detail="Repartidor no encontrado")
    user = await db.get(User, dp.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Cuenta del repartidor no encontrada")

    history = await db.scalar(
        text("""
            SELECT
                (SELECT count(*) FROM orders WHERE delivery_person_id = :id OR user_id = :uid)
              + (SELECT count(*) FROM shipments WHERE delivery_person_id = :id
                    OR created_by_id = :uid OR cancelled_by = :uid)
              + (SELECT count(*) FROM delivery_payouts WHERE delivery_person_id = :id)
              + (SELECT count(*) FROM cash_advances WHERE delivery_person_id = :id OR approved_by = :uid)
              + (SELECT count(*) FROM delivery_incidents WHERE courier_id = :id OR customer_id = :uid)
              + (SELECT count(*) FROM reviews WHERE user_id = :uid)
              + (SELECT count(*) FROM reservations WHERE user_id = :uid OR cancelled_by = :uid)
              + (SELECT count(*) FROM mandados WHERE user_id = :uid OR delivery_person_id = :id)
              + (SELECT count(*) FROM store_requests WHERE user_id = :uid)
              + (SELECT count(*) FROM restaurant_users WHERE user_id = :uid)
              + (SELECT count(*) FROM restaurants WHERE owner_id = :uid OR approved_by = :uid)
        """),
        {"id": dp.id, "uid": user.id},
    )
    if int(history or 0) > 0:
        raise HTTPException(
            status_code=400,
            detail=(
                "Este repartidor ya tiene historial de pedidos o pagos. "
                "Dalo de baja para conservar el historial."
            ),
        )

    for statement in (
        "DELETE FROM push_tokens WHERE user_id = :uid",
        "DELETE FROM saved_addresses WHERE user_id = :uid",
        "DELETE FROM user_carts WHERE user_id = :uid",
        "DELETE FROM audit_logs WHERE user_id = :uid",
        "DELETE FROM delivery_locations WHERE delivery_person_id = :id",
        "UPDATE users SET referred_by = NULL WHERE referred_by = :uid",
    ):
        await db.execute(text(statement), {"id": dp.id, "uid": user.id})

    await db.delete(dp)
    await db.delete(user)
    await log_action(
        db, current_user.id, "courier.delete", "delivery_person", dp.id,
        {"name": user.name, "email": user.email},
    )
    await db.commit()
    return {"deleted": True}
