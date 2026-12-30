from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import csv
import io
import json
import re
import unicodedata
from uuid import UUID

import segno

from fastapi import APIRouter, Depends, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import and_, bindparam, or_, select, text, update, delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.api.deps import get_current_user, get_optional_user, require_superuser
from app.db.session import get_db
from app.models.analytics_event import AnalyticsEvent
from app.models.menu_category import MenuCategory
from app.models.menu_item import MenuItem
from app.models.menu_item_stock_movement import MenuItemStockMovement
from app.models.menu_option import MenuOption, MenuOptionGroup
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.restaurant_payout import RestaurantPayout
from app.models.restaurant_user import RestaurantUser
from app.models.rental_booking import RentalBooking
from app.models.user import User
from app.models.order import Order
from app.schemas.common import GeoPoint, PaginationParams
from app.schemas.restaurant import (CategoryCreate, EarningsLodgingItem, EarningsOrderItem, EarningsOut, MenuCategoryOut,
                                    MenuItemCreate, MenuItemOut, MenuItemAvailabilityUpdate,
                                    MenuItemUpdate, MenuItemsBulkDelete,
                                    MenuItemOptionsUpdate, MenuOptionGroupOut,
                                    RestaurantListItem, RestaurantOut,
                                    RestaurantPayoutOut, RestaurantLocationUpdate,
                                    RestaurantOpenStatus, RestaurantProfileUpdate,
                                    RestaurantSalesPauseOut, RestaurantSalesPauseRequest,
                                    RestaurantCommissionUpdate,
                                    RestaurantScheduleUpdate, ScheduleEntry,
                                    ClosureCreate, ClosureOut,
                                    AffiliationProof, AffiliationMethod)
from app.models.receipt_validation import ReceiptValidation
from app.services.affiliation_payment_service import (
    affiliation_fee,
    affiliation_plans,
    affiliation_price,
    schedule_affiliation_validation,
)
from app.services.geocode_service import geocode_structured
from app.schemas.order import (
    CancelOrderRequest,
    OrderOut,
    OrderPricesUpdate,
    OrderStatusUpdate,
    ScheduledApprovalRequest,
)
from app.services.cancellation_service import apply_cancellation
from app.services.affiliation_qr_service import send_affiliation_qr_email
from app.services.file_service import delete_upload, save_upload
from app.services.geo_service import get_nearby_restaurants
from app.services.route_service import route_distances_bulk
from app.services import public_cache
from app.services.loyalty_service import award_on_delivery
from app.services.menu_import_service import (
    MenuImportError,
    apply_import,
    inspect_import_file,
    load_import_mapping,
    preview_import,
    save_import_mapping,
)
from app.services.push_service import schedule_available_order, schedule_courier_preparing, schedule_courier_ready, schedule_customer_scheduled_approved, schedule_customer_scheduled_rejected, schedule_order_price_update, schedule_order_status, schedule_admin_payout_request
from app.services.scheduled_service import ScheduledOrderError, enforce_scheduled_rules
from app.services.schedule_service import (
    get_closures,
    get_schedules,
    get_timezone,
    local_today,
    open_state_map,
    restaurant_open_state,
)
from app.services.settlement_service import is_order_settleable
from app.services.order_service import get_approval_timeout_min, get_commission_rate, get_setting_value
from app.services.rounding import round_half_down
from app.services.order_serialization import order_out
from app.services.onboarding_service import business_onboarding
from app.services.restaurant_access import (
    FINANCE_ROLES, MANAGE_ROLES, ORDER_ROLES, OWNER_ROLES,
    have_role, my_restaurants, restaurant_role,
)
from app.services.audit_service import log_action
from app.api.v1.orders import _get_ws_manager


router = APIRouter()


async def _set_effective_commission(db: AsyncSession, restaurant: Restaurant) -> Restaurant:
    restaurant.effective_commission_percentage = await get_commission_rate(db, restaurant)
    return restaurant


def _apply_open_state(restaurant: Restaurant, state: dict) -> Restaurant:
    restaurant.is_open_now = state["is_open_now"]
    restaurant.open_message = state["message"]
    restaurant.today_hours = state["today_hours"]
    restaurant.sales_paused = bool(state.get("sales_paused"))
    restaurant.sales_paused_until = state.get("sales_paused_until")
    restaurant.sales_pause_reason = state.get("sales_pause_reason")
    restaurant.closure_active = bool(state.get("closure_active"))
    restaurant.closure_until = state.get("closure_until")
    return restaurant


def _apply_listing_state(restaurant, state: dict | None) -> None:
    sales_paused = bool(state and state.get("sales_paused"))
    closure_active = bool(state and state.get("closure_active"))
    restaurant.sales_paused = sales_paused
    restaurant.sales_paused_until = (
        state.get("sales_paused_until") if sales_paused else None
    )
    restaurant.sales_pause_reason = (
        state.get("sales_pause_reason") if sales_paused else None
    )
    restaurant.closure_active = closure_active
    restaurant.closure_until = state.get("closure_until") if closure_active else None
    if closure_active:
        restaurant.is_open_now = False
        restaurant.open_message = state["message"]
    elif sales_paused:
        restaurant.is_open_now = False
        restaurant.open_message = state["message"]
    elif state and state["has_schedule"] and restaurant.is_open:
        restaurant.is_open_now = state["is_open_now"]
        restaurant.open_message = state["message"]
    elif restaurant.business_type in ("rental", "lodging") and not (
        state and state["has_schedule"]
    ):
        restaurant.is_open_now = bool(restaurant.is_open)
        restaurant.open_message = (
            "Disponible para reservar" if restaurant.is_open else "No disponible"
        )
    else:
        restaurant.is_open_now = False
        restaurant.open_message = (
            "Sin horario configurado"
            if state and not state["has_schedule"]
            else "Cerrado"
        )


def _slugify(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:120] or "restaurante"


async def _unique_slug(db: AsyncSession, base: str, restaurant_id=None) -> str:
    candidate = base
    counter = 2
    while True:
        stmt = select(Restaurant.id).where(Restaurant.slug == candidate)
        if restaurant_id:
            stmt = stmt.where(Restaurant.id != restaurant_id)
        exists = (await db.execute(stmt)).scalar_one_or_none()
        if not exists:
            return candidate
        candidate = f"{base[:110]}-{counter}"
        counter += 1


async def _delivery_pricing(db: AsyncSession):
    base = Decimal(str(await get_setting_value(db, "DELIVERY_BASE_FEE", "25.0")))
    try:
        free = float(await get_setting_value(db, "DELIVERY_FREE_RADIUS_KM", "1"))
    except (TypeError, ValueError):
        free = 1.0
    try:
        extra = Decimal(str(await get_setting_value(db, "DELIVERY_EXTRA_FEE_PER_KM", "5.0")))
    except (TypeError, ValueError):
        extra = Decimal("5.0")
    return base, free, extra


def _estimate_delivery_fee(item: RestaurantListItem, base: Decimal, free: float, extra: Decimal) -> Decimal:
    """El campo delivery_fee del restaurante solo aplica a entrega propia."""
    if item.delivery_mode == "own":
        return Decimal(str(item.delivery_fee or 0))
    if item.distance_m is None:
        return round_half_down(base)
    km = Decimal(str(item.distance_m)) / Decimal("1000")
    extra_km = max(Decimal("0"), km - Decimal(str(free)))
    # Mismo redondeo a pesos enteros que calculate_order_totals.
    return round_half_down(base + extra_km * extra)


async def _apply_delivery_estimates(
    db: AsyncSession,
    items: list[RestaurantListItem],
    lat: float | None,
    lng: float | None,
    base: Decimal,
    free: float,
    extra: Decimal,
) -> None:
    """Usa la misma distancia de ruta (OSRM) que el checkout para estimar envíos."""
    if lat is not None and lng is not None and items:
        ids = [str(item.id) for item in items]
        stmt = text(
            "SELECT id::text AS id, "
            "ST_Y(location::geometry) AS lat, ST_X(location::geometry) AS lng "
            "FROM restaurants WHERE id::text IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        try:
            rows = (await db.execute(stmt, {"ids": ids})).mappings().all()
            coords = {
                row["id"]: (float(row["lat"]), float(row["lng"]))
                for row in rows
                if row["lat"] is not None and row["lng"] is not None
            }
        except Exception:
            coords = {}
        pairs = []
        for item in items:
            coord = coords.get(str(item.id))
            if coord is None:
                pairs.append(None)
            else:
                pairs.append((coord[0], coord[1], float(lat), float(lng)))
        try:
            distances = await route_distances_bulk(db, pairs)
        except Exception:
            distances = [None] * len(items)
        for item, distance in zip(items, distances):
            if distance is not None:
                item.distance_m = float(distance[0]) * 1000.0
    for item in items:
        item.estimated_delivery_fee = _estimate_delivery_fee(item, base, free, extra)


@router.get("/counts")
async def restaurant_counts(
    db: AsyncSession = Depends(get_db),
):
    """Conteo público de negocios activos por tipo."""
    today = await local_today(db)
    rows = (
        await db.execute(
            select(
                Restaurant.business_type,
                Restaurant.appointments_enabled,
                Restaurant.catalog_enabled,
            ).where(
                Restaurant.status == "active",
                Restaurant.affiliation_expires_at.is_not(None),
                Restaurant.affiliation_expires_at >= today,
            )
        )
    ).all()
    counts = {"restaurant": 0, "store": 0, "services": 0, "rental": 0, "lodging": 0}
    for business_type, appointments_enabled, catalog_enabled in rows:
        if business_type == "restaurant":
            counts["restaurant"] += 1
        if business_type == "store" or (
            appointments_enabled and catalog_enabled
        ):
            counts["store"] += 1
        if business_type == "services":
            counts["services"] += 1
        if business_type == "rental":
            counts["rental"] += 1
        if business_type == "lodging":
            counts["lodging"] += 1
    return counts


async def _log_search(db: AsyncSession, query: str | None, results_count: int) -> None:
    clean = (query or "").strip()
    if len(clean) < 2:
        return
    try:
        db.add(
            AnalyticsEvent(
                event_type="search",
                path="/web/restaurants",
                event_data={
                    "query": clean[:100],
                    "results": int(results_count),
                },
            )
        )
        await db.commit()
    except Exception:
        await db.rollback()


@router.get("", response_model=list[RestaurantListItem])
async def list_restaurants(
    lat: float | None = None,
    lng: float | None = None,
    q: str | None = None,
    open_now: bool | None = None,
    max_fee: float | None = None,
    min_rating: float | None = None,
    free_delivery: bool | None = None,
    sort: str | None = None,
    business_type: str | None = "restaurant",
    services: bool | None = None,
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_db),
):
    cache_key = "|".join(
        [
            "list",
            f"{round(float(lat), 3)}" if lat is not None else "",
            f"{round(float(lng), 3)}" if lng is not None else "",
            (q or "").strip().lower(),
            str(open_now),
            str(max_fee),
            str(min_rating),
            str(free_delivery),
            str(sort),
            str(business_type),
            str(services),
            str(pagination.skip),
            str(pagination.limit),
        ]
    )
    cached = public_cache.get(cache_key)
    if cached is not None:
        await _log_search(db, q, len(cached))
        return [RestaurantListItem.model_validate(row) for row in cached]

    if lat is not None and lng is not None and not services:
        items = await get_nearby_restaurants(
            db, lat=lat, lng=lng, q=q, skip=pagination.skip, limit=pagination.limit,
            business_type=business_type,
        )
        states = await open_state_map(db, [item.id for item in items])
        for item in items:
            _apply_listing_state(item, states.get(item.id))
        base, free, extra = await _delivery_pricing(db)
        await _apply_delivery_estimates(db, items, lat, lng, base, free, extra)
        result = _filter_restaurants(items, open_now, max_fee, min_rating, free_delivery, sort)
        public_cache.put(cache_key, [row.model_dump() for row in result])
        await _log_search(db, q, len(result))
        return result

    stmt = select(Restaurant).where(
        Restaurant.status == "active",
        Restaurant.affiliation_expires_at.is_not(None),
        Restaurant.affiliation_expires_at >= await local_today(db),
    )
    if business_type and business_type != "all":
        if business_type == "store":
            stmt = stmt.where(or_(
                Restaurant.business_type == "store",
                and_(
                    Restaurant.appointments_enabled.is_(True),
                    Restaurant.catalog_enabled.is_(True),
                ),
            ))
        else:
            stmt = stmt.where(Restaurant.business_type == business_type)
    if services:
        stmt = stmt.where(Restaurant.appointments_enabled.is_(True))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Restaurant.name.ilike(like),
                Restaurant.cuisine.ilike(like),
                Restaurant.description.ilike(like),
                Restaurant.id.in_(
                    select(MenuItem.restaurant_id).where(MenuItem.name.ilike(like))
                ),
                Restaurant.id.in_(
                    select(MenuCategory.restaurant_id).where(MenuCategory.name.ilike(like))
                ),
            )
        )
    stmt = stmt.offset(pagination.skip).limit(pagination.limit)
    result = await db.execute(stmt)
    restaurants = list(result.scalars().all())
    states = await open_state_map(db, [r.id for r in restaurants])
    for restaurant in restaurants:
        _apply_listing_state(restaurant, states.get(restaurant.id))
    items = [RestaurantListItem.model_validate(r) for r in restaurants]
    base, free, extra = await _delivery_pricing(db)
    await _apply_delivery_estimates(db, items, lat, lng, base, free, extra)
    result = _filter_restaurants(items, open_now, max_fee, min_rating, free_delivery, sort)
    public_cache.put(cache_key, [row.model_dump() for row in result])
    await _log_search(db, q, len(result))
    return result


def _filter_restaurants(
    items: list[RestaurantListItem],
    open_now: bool | None,
    max_fee: float | None,
    min_rating: float | None,
    free_delivery: bool | None,
    sort: str | None,
) -> list[RestaurantListItem]:
    result = list(items)
    def fee(item) -> float:
        value = item.estimated_delivery_fee
        if value is None:
            value = item.delivery_fee
        return float(value or 0)

    if open_now is not None:
        result = [r for r in result if bool(r.is_open_now) == open_now]
    if max_fee is not None:
        result = [r for r in result if fee(r) <= max_fee]
    if min_rating is not None:
        result = [r for r in result if float(r.rating or 0) >= min_rating]
    if free_delivery:
        result = [r for r in result if fee(r) == 0]

    if sort == "rating":
        result.sort(key=lambda r: float(r.rating or 0), reverse=True)
    elif sort == "fee":
        result.sort(key=lambda r: fee(r))
    elif sort == "distance":
        result.sort(key=lambda r: r.distance_m if r.distance_m is not None else 10**9)
    return result


@router.get("/my", response_model=list[RestaurantListItem])
async def list_my_restaurants(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = (
        select(Restaurant)
        .where(Restaurant.owner_id == current_user.id)
        .offset(0).limit(100)
    )
    result = await db.execute(stmt)
    restaurants = list(result.scalars().all())
    if not restaurants:
        restaurants = await my_restaurants(db, current_user)
    states = await open_state_map(db, [r.id for r in restaurants])
    for restaurant in restaurants:
        _apply_listing_state(restaurant, states.get(restaurant.id))
    return [RestaurantListItem.model_validate(r) for r in restaurants]


@router.get("/my-restaurant", response_model=RestaurantOut)
async def get_my_restaurant(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(Restaurant).where(Restaurant.owner_id == current_user.id).limit(1)
    result = await db.execute(stmt)
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        owned = await my_restaurants(db, current_user)
        restaurant = owned[0] if owned else None
    if not restaurant:
        raise HTTPException(status_code=404, detail="No tienes un restaurante registrado")
    state = await restaurant_open_state(db, restaurant)
    _apply_open_state(restaurant, state)
    restaurant.viewer_role = await restaurant_role(db, restaurant.id, current_user)
    return await _set_effective_commission(db, restaurant)


class MyBusinessOut(BaseModel):
    id: UUID
    name: str
    business_type: str
    address: str
    status: str
    is_open: bool
    viewer_role: str
    can_manage: bool
    affiliation_expires_at: date | None = None
    logo_url: str | None = None


class MyBusinessCreate(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    business_type: str = Field(default="restaurant", max_length=30)
    address: str = Field(min_length=4, max_length=400)
    phone: str | None = Field(default=None, max_length=20)
    neighborhood: str | None = Field(default=None, max_length=120)
    landmark: str | None = Field(default=None, max_length=200)
    lat: float
    lng: float
    plan_months: int | None = Field(default=None, ge=1, le=12)


BUSINESS_TYPES = {"restaurant", "store", "services", "rental", "lodging", "other"}
MAX_BUSINESSES_PER_OWNER = 20


def _my_business_out(restaurant: Restaurant, role: str) -> MyBusinessOut:
    return MyBusinessOut(
        id=restaurant.id,
        name=restaurant.name,
        business_type=restaurant.business_type,
        address=restaurant.address,
        status=restaurant.status,
        is_open=bool(restaurant.is_open),
        viewer_role=role,
        can_manage=role in MANAGE_ROLES or role == "admin",
        affiliation_expires_at=restaurant.affiliation_expires_at,
        logo_url=restaurant.logo_url,
    )


@router.get("/mine", response_model=list[MyBusinessOut])
async def list_all_my_businesses(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Todos los negocios donde el usuario tiene acceso, con su rol en cada uno."""
    result = await db.execute(
        select(Restaurant)
        .where(
            or_(
                Restaurant.owner_id == current_user.id,
                Restaurant.id.in_(
                    select(RestaurantUser.restaurant_id).where(
                        RestaurantUser.user_id == current_user.id,
                        RestaurantUser.is_active.is_(True),
                    )
                ),
            )
        )
        .order_by(Restaurant.name)
    )
    restaurants = list(result.scalars().unique().all())
    output = []
    for restaurant in restaurants:
        role = await restaurant_role(db, restaurant.id, current_user) or "staff"
        output.append(_my_business_out(restaurant, role))
    return output


@router.get("/affiliation-plans")
async def list_global_affiliation_plans(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Planes de afiliación disponibles para cualquier negocio nuevo."""
    return await affiliation_plans(db)


@router.post("/mine", response_model=MyBusinessOut, status_code=201)
async def create_my_business(
    body: MyBusinessCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Crea otro negocio independiente para el usuario autenticado."""
    name = body.name.strip()
    address = body.address.strip()
    if not name or not address:
        raise HTTPException(status_code=400, detail="Escribe el nombre y la dirección")
    if body.business_type not in BUSINESS_TYPES:
        raise HTTPException(status_code=400, detail="Tipo de negocio no válido")
    if not (-90 <= body.lat <= 90 and -180 <= body.lng <= 180):
        raise HTTPException(status_code=400, detail="Ubicación no válida")
    plan_months = body.plan_months or 12
    if plan_months not in (1, 3, 6, 12):
        raise HTTPException(status_code=400, detail="Plan de afiliación no válido")

    owned = await db.scalar(
        select(func.count(Restaurant.id)).where(Restaurant.owner_id == current_user.id)
    )
    if int(owned or 0) >= MAX_BUSINESSES_PER_OWNER:
        raise HTTPException(
            status_code=400,
            detail="Alcanzaste el máximo de negocios por cuenta",
        )

    business_type = body.business_type
    restaurant = Restaurant(
        owner_id=current_user.id,
        name=name[:150],
        slug=await _unique_slug(db, _slugify(name)),
        address=address,
        phone=(body.phone or "").strip() or None,
        neighborhood=(body.neighborhood or "").strip() or None,
        landmark=(body.landmark or "").strip() or None,
        location=f"SRID=4326;POINT({body.lng} {body.lat})",
        business_type=business_type,
        status="pending",
        is_open=False,
        public_page_enabled=False,
        delivery_mode="platform",
        delivery_enabled=business_type not in ("services", "rental", "lodging", "other"),
        pickup_enabled=business_type in ("services", "rental", "lodging", "other"),
        catalog_enabled=business_type not in ("rental", "lodging"),
        accepts_custom_requests=business_type not in (
            "restaurant",
            "services",
            "rental",
            "lodging",
        ),
        affiliation_plan_months=plan_months,
    )
    db.add(restaurant)
    await db.flush()
    db.add(
        RestaurantUser(
            restaurant_id=restaurant.id,
            user_id=current_user.id,
            role="owner",
            is_active=True,
        )
    )
    await db.commit()
    await db.refresh(restaurant)
    return _my_business_out(restaurant, "owner")


@router.get("/public/{slug}", response_model=RestaurantOut)
async def get_public_restaurant(slug: str, db: AsyncSession = Depends(get_db)):
    today_local = await local_today(db)
    result = await db.execute(
        select(Restaurant)
        .where(
            Restaurant.slug == slug,
            Restaurant.public_page_enabled.is_(True),
            Restaurant.status == "active",
            Restaurant.affiliation_expires_at.is_not(None),
            Restaurant.affiliation_expires_at >= today_local,
        )
        .options(selectinload(Restaurant.categories), selectinload(Restaurant.menu))
    )
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    state = await restaurant_open_state(db, restaurant)
    _apply_open_state(restaurant, state)
    return await _set_effective_commission(db, restaurant)


@router.get("/{restaurant_id}", response_model=RestaurantOut)
async def get_restaurant(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    detail_key = f"detail:{restaurant_id}"
    if current_user is None:
        cached = public_cache.get(detail_key)
        if cached is not None:
            return RestaurantOut.model_validate(cached)
    stmt = (
        select(Restaurant)
        .where(Restaurant.id == restaurant_id)
        .options(selectinload(Restaurant.categories), selectinload(Restaurant.menu))
    )
    result = await db.execute(stmt)
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    role = await restaurant_role(db, restaurant.id, current_user) if current_user else None
    if restaurant.status != "active" and role is None:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    is_admin = bool(current_user and current_user.is_superuser)
    today_local = await local_today(db)
    expired = (
        restaurant.affiliation_expires_at is None
        or restaurant.affiliation_expires_at < today_local
    )
    if expired and role is None and not is_admin:
        raise HTTPException(status_code=404, detail="Restaurante no disponible")
    state = await restaurant_open_state(db, restaurant)
    _apply_open_state(restaurant, state)
    restaurant.viewer_role = role
    restaurant.affiliated = not expired
    if restaurant.affiliation_expires_at is not None:
        restaurant.affiliation_days_left = (
            restaurant.affiliation_expires_at - today_local
        ).days
    out = RestaurantOut.model_validate(
        await _set_effective_commission(db, restaurant)
    )
    if not restaurant.show_address and role is None and not is_admin:
        out.address = ""
    if current_user is None:
        public_cache.put(detail_key, out.model_dump())
    return out


@router.get("/{restaurant_id}/onboarding")
async def get_restaurant_onboarding(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    if not current_user.is_superuser and not await have_role(
        db, restaurant.id, current_user, MANAGE_ROLES
    ):
        raise HTTPException(status_code=403, detail="No tienes acceso a este negocio")
    return await business_onboarding(db, restaurant)


@router.get("/{restaurant_id}/open-status", response_model=RestaurantOpenStatus)
async def get_open_status(restaurant_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    state = await restaurant_open_state(db, restaurant)
    tz = await get_timezone(db)
    return RestaurantOpenStatus(
        restaurant_id=restaurant.id,
        is_open_now=state["is_open_now"],
        message=state["message"],
        sales_paused=bool(state.get("sales_paused")),
        sales_paused_until=state.get("sales_paused_until"),
        sales_pause_reason=state.get("sales_pause_reason"),
        closure_active=bool(state.get("closure_active")),
        closure_until=state.get("closure_until"),
        today_hours=state["today_hours"],
        has_schedule=state["has_schedule"],
        next_open_at=state["next_open_at"],
        timezone=str(tz),
    )


@router.post(
    "/{restaurant_id}/sales-pause", response_model=RestaurantSalesPauseOut
)
async def pause_restaurant_sales(
    restaurant_id: str,
    body: RestaurantSalesPauseRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(
            status_code=403, detail="No tienes permiso para pausar ventas"
        )
    if restaurant.status != "active":
        raise HTTPException(
            status_code=400, detail="El negocio todavía no está activo"
        )
    if not restaurant.is_open:
        raise HTTPException(
            status_code=400,
            detail="El negocio está cerrado. Actívalo antes de pausar ventas.",
        )
    now = datetime.now(timezone.utc)
    restaurant.sales_paused_at = now
    restaurant.sales_paused_until = (
        now + timedelta(minutes=body.duration_minutes)
        if body.duration_minutes is not None
        else None
    )
    reason = (body.reason or "").strip()
    restaurant.sales_pause_reason = reason[:120] or None
    await db.commit()
    await db.refresh(restaurant)
    public_cache.clear()
    state = await restaurant_open_state(db, restaurant)
    return RestaurantSalesPauseOut(
        restaurant_id=restaurant.id,
        sales_paused=bool(state.get("sales_paused")),
        sales_paused_until=state.get("sales_paused_until"),
        sales_pause_reason=state.get("sales_pause_reason"),
        message=state["message"],
    )


@router.post(
    "/{restaurant_id}/sales-resume", response_model=RestaurantSalesPauseOut
)
async def resume_restaurant_sales(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(
            status_code=403, detail="No tienes permiso para reanudar ventas"
        )
    restaurant.sales_paused_at = None
    restaurant.sales_paused_until = None
    restaurant.sales_pause_reason = None
    await db.commit()
    await db.refresh(restaurant)
    public_cache.clear()
    state = await restaurant_open_state(db, restaurant)
    return RestaurantSalesPauseOut(
        restaurant_id=restaurant.id,
        sales_paused=False,
        sales_paused_until=None,
        sales_pause_reason=None,
        message=state["message"],
    )


@router.get("/{restaurant_id}/qr")
async def get_restaurant_qr(
    restaurant_id: str,
    format: str = "svg",
    download: bool = False,
    scale: int = 16,
    target: str = "menu",
    db: AsyncSession = Depends(get_db),
):
    """QR listo para imprimir con el enlace público del negocio o la APK."""
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    if target not in ("menu", "apk", "iphone"):
        raise HTTPException(status_code=400, detail="Tipo de QR no válido")

    slug = restaurant.slug or str(restaurant.id)
    if target == "apk":
        public_url = f"{settings.APP_URL.rstrip('/')}/web/app/apk"
    elif target == "iphone":
        public_url = f"{settings.APP_URL.rstrip('/')}/web/app#iphone"
    else:
        public_url = f"{settings.APP_URL.rstrip('/')}/r/{slug}"
    kind = "png" if format.lower() == "png" else "svg"
    safe_scale = min(max(int(scale or 16), 4), 30)
    qr = segno.make(public_url, error="q")

    buffer = io.BytesIO()
    qr.save(
        buffer,
        kind=kind,
        scale=safe_scale,
        border=4,
        dark="#000000",
        light="#ffffff",
    )
    headers = {"Cache-Control": "public, max-age=3600"}
    if download:
        prefix = {
            "apk": "qr-apk-",
            "iphone": "qr-iphone-",
        }.get(target, "qr-")
        filename = f"{prefix}{slug}.{kind}"
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return Response(
        content=buffer.getvalue(),
        media_type="image/png" if kind == "png" else "image/svg+xml",
        headers=headers,
    )


@router.post("/{restaurant_id}/qr/email")
async def email_restaurant_qr(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Reenvía el QR al correo del dueño del negocio."""
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    if not current_user.is_superuser and not await have_role(
        db, restaurant.id, current_user, MANAGE_ROLES
    ):
        raise HTTPException(status_code=403, detail="No tienes acceso a este negocio")

    sent, detail = await send_affiliation_qr_email(db, restaurant)
    return {"sent": sent, "detail": None if sent else detail}


@router.get("/{restaurant_id}/schedule", response_model=list[ScheduleEntry])
async def get_restaurant_schedule(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    schedules = await get_schedules(db, restaurant_id)
    return [
        ScheduleEntry(
            day_of_week=row.day_of_week,
            open_time=row.open_time.strftime("%H:%M"),
            close_time=row.close_time.strftime("%H:%M"),
            is_closed=row.is_closed,
        )
        for row in schedules
    ]


@router.put("/{restaurant_id}/schedule", response_model=list[ScheduleEntry])
async def update_restaurant_schedule(
    restaurant_id: str,
    body: RestaurantScheduleUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    from app.models.restaurant_schedule import RestaurantSchedule

    existing = await db.execute(
        select(RestaurantSchedule).where(RestaurantSchedule.restaurant_id == restaurant_id)
    )
    for row in existing.scalars().all():
        await db.delete(row)

    created = []
    for entry in body.entries:
        try:
            open_time = datetime.strptime(entry.open_time, "%H:%M").time()
            close_time = datetime.strptime(entry.close_time, "%H:%M").time()
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Formato de hora inválido. Usa HH:MM",
            ) from exc
        row = RestaurantSchedule(
            restaurant_id=restaurant.id,
            day_of_week=entry.day_of_week,
            open_time=open_time,
            close_time=close_time,
            is_closed=entry.is_closed,
        )
        db.add(row)
        created.append(entry)

    await db.commit()
    await db.refresh(restaurant)
    return created


@router.get("/{restaurant_id}/closures", response_model=list[ClosureOut])
async def list_restaurant_closures(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")
    return await get_closures(db, restaurant.id)


@router.post(
    "/{restaurant_id}/closures", response_model=ClosureOut, status_code=201
)
async def create_restaurant_closure(
    restaurant_id: str,
    body: ClosureCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.models.restaurant_closure import RestaurantClosure

    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")
    if body.end_date < body.start_date:
        raise HTTPException(
            status_code=400,
            detail="La fecha de fin no puede ser anterior a la fecha de inicio.",
        )
    today = await local_today(db)
    if body.end_date < today:
        raise HTTPException(
            status_code=400, detail="La fecha de fin ya pasó."
        )
    if (body.end_date - body.start_date).days > 366:
        raise HTTPException(
            status_code=400,
            detail="El cierre no puede durar más de un año.",
        )
    closure = RestaurantClosure(
        restaurant_id=restaurant.id,
        start_date=body.start_date,
        end_date=body.end_date,
        reason=(body.reason or "").strip() or None,
        created_by=current_user.id,
    )
    db.add(closure)
    await db.commit()
    await db.refresh(closure)
    public_cache.clear()
    return closure


@router.delete("/{restaurant_id}/closures/{closure_id}", status_code=204)
async def delete_restaurant_closure(
    restaurant_id: str,
    closure_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.models.restaurant_closure import RestaurantClosure

    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")
    try:
        closure_uuid = UUID(closure_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail="Cierre no encontrado") from None
    closure = await db.get(RestaurantClosure, closure_uuid)
    if not closure or closure.restaurant_id != restaurant.id:
        raise HTTPException(status_code=404, detail="Cierre no encontrado")
    await db.delete(closure)
    await db.commit()
    public_cache.clear()
    return Response(status_code=204)


@router.post("/{restaurant_id}/menu", response_model=MenuItemOut, status_code=201)
async def create_menu_item(
    restaurant_id: str,
    body: MenuItemCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    if body.price_on_request and not restaurant.accepts_custom_requests:
        raise HTTPException(
            status_code=400,
            detail="Activa 'Pedidos especiales' en el perfil del negocio para usar Precio a cotizar.",
        )
    if body.open_price and body.price_on_request:
        raise HTTPException(
            status_code=400,
            detail="Un producto no puede tener Precio abierto y Precio a cotizar al mismo tiempo.",
        )

    item = MenuItem(restaurant_id=restaurant.id, **body.model_dump())
    if item.stock_quantity is not None and item.stock_quantity <= 0:
        item.is_available = False
        item.availability_status = "out_of_stock"
    db.add(item)
    await db.commit()
    await db.refresh(item)
    if restaurant.inventory_enabled and item.stock_quantity is not None:
        try:
            from app.services.inventory_service import _alert_low_stock

            await _alert_low_stock(db, restaurant, item)
            await db.commit()
            await db.refresh(item)
        except Exception:
            await db.rollback()
    return item


@router.post("/{restaurant_id}/categories", response_model=MenuCategoryOut, status_code=201)
async def create_menu_category(
    restaurant_id: str,
    body: CategoryCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    cat = MenuCategory(restaurant_id=restaurant.id, name=body.name)
    db.add(cat)
    await db.commit()
    await db.refresh(cat)
    return cat


@router.patch("/{restaurant_id}/categories/{category_id}", response_model=MenuCategoryOut)
async def update_menu_category(
    restaurant_id: str,
    category_id: str,
    body: CategoryCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    try:
        category_uuid = UUID(category_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Categoría no encontrada") from None
    category = await db.get(MenuCategory, category_uuid)
    if not category or str(category.restaurant_id) != str(restaurant.id):
        raise HTTPException(status_code=404, detail="Categoría no encontrada")
    category.name = body.name.strip()
    await db.commit()
    await db.refresh(category)
    return category


@router.delete("/{restaurant_id}/categories/{category_id}", status_code=204)
async def delete_menu_category(
    restaurant_id: str,
    category_id: str,
    move_to: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    try:
        category_uuid = UUID(category_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Categoría no encontrada") from None
    category = await db.get(MenuCategory, category_uuid)
    if not category or str(category.restaurant_id) != str(restaurant.id):
        raise HTTPException(status_code=404, detail="Categoría no encontrada")

    destination_id = None
    if move_to and move_to != "none":
        try:
            destination_uuid = UUID(move_to)
        except ValueError:
            raise HTTPException(status_code=400, detail="Categoría destino inválida") from None
        if destination_uuid == category.id:
            raise HTTPException(status_code=400, detail="Elige otra categoría destino")
        destination = await db.get(MenuCategory, destination_uuid)
        if not destination or str(destination.restaurant_id) != str(restaurant.id):
            raise HTTPException(status_code=400, detail="Categoría destino inválida")
        destination_id = destination.id

    await db.execute(
        update(MenuItem)
        .where(MenuItem.category_id == category.id)
        .values(category_id=destination_id)
    )
    await log_action(
        db, current_user.id, "menu.category.delete", "restaurant", restaurant.id,
        {"category": category.name, "moved_to": str(destination_id) if destination_id else None},
    )
    await db.delete(category)
    await db.commit()
    return Response(status_code=204)


@router.get("/{restaurant_id}/menu/export")
async def export_menu_file(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Descarga el menu actual en CSV para editarlo y volver a importarlo."""
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    categories = (
        await db.execute(
            select(MenuCategory).where(MenuCategory.restaurant_id == restaurant.id)
        )
    ).scalars().all()
    category_names = {category.id: category.name for category in categories}
    items = (
        await db.execute(
            select(MenuItem).where(MenuItem.restaurant_id == restaurant.id)
        )
    ).scalars().all()
    items = sorted(
        items,
        key=lambda item: (
            (category_names.get(item.category_id) or "zzz").casefold(),
            (item.name or "").casefold(),
        ),
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["nombre", "precio", "categoria", "descripcion", "disponible"])
    for item in items:
        writer.writerow([
            item.name,
            f"{Decimal(item.price or 0):.2f}",
            category_names.get(item.category_id, ""),
            item.description or "",
            "si" if item.is_available else "no",
        ])

    content = "\ufeff" + output.getvalue()
    return Response(
        content=content.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="mi-menu.csv"'},
    )


@router.post("/{restaurant_id}/menu/import/inspect")
async def inspect_menu_file(
    restaurant_id: str,
    file: UploadFile,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lee el archivo y devuelve hojas, columnas y filas para mapearlas."""
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    data = await file.read()
    try:
        inspected = inspect_import_file(file.filename or "", data)
    except MenuImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    inspected["saved_mapping"] = await load_import_mapping(db, str(restaurant.id))
    return inspected


@router.post("/{restaurant_id}/menu/import")
async def import_menu_file(
    restaurant_id: str,
    file: UploadFile,
    mapping: str | None = Form(None),
    dry_run: bool = True,
    save_mapping: bool = True,
    create_missing: bool = True,
    create_categories: bool = True,
    update_existing: bool = True,
    skip_zero_price: bool = True,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Importa o actualiza el menu desde un archivo Excel o CSV.

    Con ``dry_run=true`` (predeterminado) solo valida y muestra la vista previa.
    Con ``dry_run=false`` aplica los cambios validos. El parametro ``mapping``
    permite indicar que columna del archivo corresponde a cada campo.
    """
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    mapping_data = None
    if mapping:
        try:
            mapping_data = json.loads(mapping)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=400,
                detail="La configuración de columnas no es válida.",
            ) from exc

    data = await file.read()
    try:
        if dry_run:
            preview = await preview_import(
                db,
                str(restaurant.id),
                file.filename or "",
                data,
                create_missing=create_missing,
                create_categories=create_categories,
                update_existing=update_existing,
                skip_zero_price=skip_zero_price,
                mapping=mapping_data,
            )
            return preview

        applied = await apply_import(
            db,
            str(restaurant.id),
            file.filename or "",
            data,
            create_missing=create_missing,
            create_categories=create_categories,
            update_existing=update_existing,
            skip_zero_price=skip_zero_price,
            mapping=mapping_data,
        )
        if mapping_data and save_mapping:
            await save_import_mapping(db, str(restaurant.id), mapping_data)
    except MenuImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    summary = applied["summary"]
    await log_action(
        db,
        current_user.id,
        "menu.import",
        "restaurant",
        restaurant.id,
        {
            "file": applied.get("file_name"),
            "created": summary.get("create"),
            "updated": summary.get("update"),
            "unchanged": summary.get("unchanged"),
            "errors": summary.get("error"),
            "mapped": bool(mapping_data),
        },
    )
    await db.commit()
    return applied


@router.delete("/{restaurant_id}/menu/{item_id}", status_code=204)
async def delete_menu_item(
    restaurant_id: str,
    item_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    try:
        item_uuid = UUID(item_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Producto no encontrado") from None
    item = await db.scalar(
        select(MenuItem).where(
            MenuItem.id == item_uuid,
            MenuItem.restaurant_id == restaurant.id,
        )
    )
    if not item:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    name = item.name
    image_url = item.image_url
    await db.execute(
        update(OrderItem)
        .where(OrderItem.menu_item_id == item.id)
        .values(menu_item_id=None)
    )
    await log_action(
        db, current_user.id, "menu.item.delete", "restaurant", restaurant.id,
        {"name": name},
    )
    await db.delete(item)
    await db.commit()
    await delete_upload(image_url, db=db)
    return Response(status_code=204)


@router.post("/{restaurant_id}/menu/bulk-delete")
async def bulk_delete_menu_items(
    restaurant_id: str,
    body: MenuItemsBulkDelete,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    item_ids = list({item_id for item_id in body.item_ids})
    items = (
        await db.execute(
            select(MenuItem).where(
                MenuItem.restaurant_id == restaurant.id,
                MenuItem.id.in_(item_ids),
            )
        )
    ).scalars().all()
    if not items:
        return {"deleted": 0}

    ids = [item.id for item in items]
    images = [item.image_url for item in items]
    names = [item.name for item in items]
    await db.execute(
        update(OrderItem)
        .where(OrderItem.menu_item_id.in_(ids))
        .values(menu_item_id=None)
    )
    await db.execute(delete(MenuItem).where(MenuItem.id.in_(ids)))
    await log_action(
        db, current_user.id, "menu.item.bulk_delete", "restaurant", restaurant.id,
        {"count": len(items), "names": names[:20]},
    )
    await db.commit()
    for image_url in images:
        await delete_upload(image_url, db=db)
    return {"deleted": len(items)}


@router.post("/{restaurant_id}/logo")
async def upload_restaurant_logo(
    restaurant_id: str,
    file: UploadFile,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    try:
        url = await save_upload(file, size=800, db=db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await delete_upload(restaurant.logo_url, db=db)
    restaurant.logo_url = url
    await db.commit()
    return {"logo_url": url}


@router.post("/{restaurant_id}/menu/{item_id}/image")
async def upload_menu_item_image(
    restaurant_id: str,
    item_id: str,
    file: UploadFile,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    item_result = await db.execute(
        select(MenuItem).where(MenuItem.id == item_id, MenuItem.restaurant_id == restaurant_id)
    )
    item = item_result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Platillo no encontrado")

    try:
        url = await save_upload(file, size=800, db=db)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await delete_upload(item.image_url, db=db)
    item.image_url = url
    await db.commit()
    return {"image_url": url}


@router.patch("/{restaurant_id}/menu/{item_id}/availability", response_model=MenuItemOut)
async def update_menu_item_availability(
    restaurant_id: str,
    item_id: str,
    body: MenuItemAvailabilityUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    item_result = await db.execute(
        select(MenuItem).where(MenuItem.id == item_id, MenuItem.restaurant_id == restaurant_id)
    )
    item = item_result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Platillo no encontrado")
    item.is_available = body.is_available
    await db.commit()
    await db.refresh(item)
    return item


@router.patch("/{restaurant_id}/menu/{item_id}", response_model=MenuItemOut)
async def update_menu_item(
    restaurant_id: str,
    item_id: str,
    body: MenuItemUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    item_result = await db.execute(
        select(MenuItem).where(MenuItem.id == item_id, MenuItem.restaurant_id == restaurant_id)
    )
    item = item_result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Platillo no encontrado")

    stock_before = item.stock_quantity
    data = body.model_dump(exclude_unset=True)
    if data.get("price_on_request") is True and not restaurant.accepts_custom_requests:
        raise HTTPException(
            status_code=400,
            detail="Activa 'Pedidos especiales' en el perfil del negocio para usar Precio a cotizar.",
        )
    open_price = data.get("open_price")
    price_on_request = data.get("price_on_request")
    if open_price is None:
        open_price = bool(item.open_price)
    if price_on_request is None:
        price_on_request = bool(item.price_on_request)
    if open_price and price_on_request:
        raise HTTPException(
            status_code=400,
            detail="Un producto no puede tener Precio abierto y Precio a cotizar al mismo tiempo.",
        )
    if "category_id" in data:
        category_id = data["category_id"]
        if category_id:
            category = await db.get(MenuCategory, category_id)
            if not category or str(category.restaurant_id) != str(restaurant.id):
                raise HTTPException(status_code=400, detail="Categoría inválida")
        else:
            data["category_id"] = None

    for key, value in data.items():
        setattr(item, key, value)

    if "stock_quantity" in data and item.stock_quantity is not None:
        previous = int(stock_before or 0)
        current = int(item.stock_quantity)
        if current != previous:
            db.add(
                MenuItemStockMovement(
                    menu_item_id=item.id,
                    delta=current - previous,
                    reason="adjustment",
                    note="Ajuste manual desde el menú",
                )
            )
        if current <= 0:
            item.is_available = False
            item.availability_status = "out_of_stock"
        elif "is_available" not in data:
            item.is_available = True
            item.availability_status = "in_stock"
        if item.low_stock_alerted_at and current > int(item.low_stock_threshold or 0):
            item.low_stock_alerted_at = None

    await db.commit()
    await db.refresh(item)
    if (
        "stock_quantity" in data
        and restaurant.inventory_enabled
        and item.stock_quantity is not None
    ):
        try:
            from app.services.inventory_service import _alert_low_stock

            await _alert_low_stock(db, restaurant, item)
            await db.commit()
            await db.refresh(item)
        except Exception:
            await db.rollback()
    return item


@router.get("/{restaurant_id}/menu/{item_id}/options", response_model=list[MenuOptionGroupOut])
async def get_menu_item_options(
    restaurant_id: str,
    item_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    result = await db.execute(
        select(MenuOptionGroup)
        .where(MenuOptionGroup.menu_item_id == item_id)
        .order_by(MenuOptionGroup.sort_order)
    )
    return result.scalars().all()


@router.put("/{restaurant_id}/menu/{item_id}/options", response_model=list[MenuOptionGroupOut])
async def update_menu_item_options(
    restaurant_id: str,
    item_id: str,
    body: MenuItemOptionsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    item_result = await db.execute(
        select(MenuItem).where(MenuItem.id == item_id, MenuItem.restaurant_id == restaurant_id)
    )
    item = item_result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Platillo no encontrado")

    existing_result = await db.execute(
        select(MenuOptionGroup).where(MenuOptionGroup.menu_item_id == item.id)
    )
    for group in existing_result.scalars().all():
        await db.delete(group)

    for group_data in body.groups:
        selection_type = group_data.selection_type
        max_selections = 1 if selection_type == "single" else group_data.max_selections
        is_required = group_data.is_required
        min_selections = max(group_data.min_selections, 1 if is_required else 0)
        if group_data.pricing_mode == "replace":
            selection_type = "single"
            max_selections = 1
            is_required = True
            min_selections = 1
            if not any(Decimal(option.price_delta or 0) > 0 for option in group_data.options):
                raise HTTPException(
                    status_code=400,
                    detail=f"'{group_data.name}': agrega al menos un precio",
                )
        if min_selections > max_selections:
            raise HTTPException(
                status_code=400,
                detail=f"'{group_data.name}': el mínimo no puede ser mayor al máximo",
            )
        group = MenuOptionGroup(
            menu_item_id=item.id,
            name=group_data.name,
            selection_type=selection_type,
            pricing_mode=group_data.pricing_mode,
            is_required=is_required,
            min_selections=min_selections,
            max_selections=max_selections,
            sort_order=group_data.sort_order,
        )
        db.add(group)
        await db.flush()
        for option_data in group_data.options:
            db.add(MenuOption(
                group_id=group.id,
                name=option_data.name,
                price_delta=option_data.price_delta,
                is_available=option_data.is_available,
                can_be_alone=option_data.can_be_alone,
                sort_order=option_data.sort_order,
            ))

    await db.commit()
    result = await db.execute(
        select(MenuOptionGroup)
        .where(MenuOptionGroup.menu_item_id == item.id)
        .order_by(MenuOptionGroup.sort_order)
    )
    return result.scalars().all()


async def _customer_phones(db: AsyncSession, orders: list[Order]) -> dict:
    """Teléfonos de los clientes para el negocio que atiende el pedido."""
    ids = {order.user_id for order in orders if order.user_id}
    if not ids:
        return {}
    rows = await db.execute(select(User.id, User.phone).where(User.id.in_(ids)))
    return {row.id: row.phone for row in rows}


@router.get("/{restaurant_id}/orders", response_model=list[OrderOut])
async def list_restaurant_orders(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, ORDER_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")
    stmt = (
        select(Order)
        .where(
            Order.restaurant_id == restaurant_id,
            or_(
                Order.requires_courier_approval.is_(False),
                Order.delivery_person_id.is_not(None),
                Order.near_closing.is_(True),
            ),
        )
        .options(selectinload(Order.items))
        .order_by(Order.created_at.desc())
    )
    if not current_user.is_superuser:
        stmt = stmt.where(
            or_(
                Order.payment_method != "transfer",
                Order.payment_status == "approved",
            )
        )
    result = await db.execute(stmt)
    orders = list(result.scalars().all())
    phones = await _customer_phones(db, orders)
    return [
        order_out(
            order,
            can_see_refund=bool(current_user.is_superuser),
            customer_phone=phones.get(order.user_id),
        )
        for order in orders
    ]


@router.patch("/{restaurant_id}/orders/{order_id}/prices", response_model=OrderOut)
async def capture_open_prices(
    restaurant_id: str,
    order_id: str,
    body: OrderPricesUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, ORDER_ROLES):
        raise HTTPException(status_code=403, detail="No puedes capturar precios de este negocio")

    try:
        order_uuid = UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Pedido no encontrado") from None
    result = await db.execute(
        select(Order)
        .where(Order.id == order_uuid, Order.restaurant_id == restaurant.id)
        .options(selectinload(Order.items))
    )
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if not order.prices_pending:
        raise HTTPException(status_code=400, detail="Este pedido no tiene precios pendientes")
    if order.status in ("in_delivery", "picked_up", "delivered", "cancelled", "delivery_failed"):
        raise HTTPException(status_code=400, detail="Ya no se puede capturar el precio de este pedido")
    if order.payment_method != "cash":
        raise HTTPException(
            status_code=400,
            detail="Los productos con precio abierto solo se cobran en efectivo.",
        )

    items_by_id = {str(item.id): item for item in (order.items or [])}
    updates = list(body.items)
    if not updates:
        raise HTTPException(status_code=400, detail="Captura al menos un precio")
    for update in updates:
        item = items_by_id.get(str(update.order_item_id))
        if not item or not item.price_pending:
            raise HTTPException(status_code=400, detail="El producto no tiene precio pendiente")
        price = round_half_down(Decimal(update.unit_price))
        if price <= 0:
            raise HTTPException(status_code=400, detail="El precio debe ser mayor a 0")
        item.unit_price = price
        item.subtotal = round_half_down(price * item.quantity)
        item.price_pending = False

    order.prices_pending = any(item.price_pending for item in (order.items or []))
    subtotal = round_half_down(sum(
        (Decimal(item.subtotal or 0) for item in (order.items or [])),
        Decimal("0"),
    ))
    fee_raw = restaurant.fixed_fee
    if fee_raw is None:
        fee_raw = await get_setting_value(db, "APP_FIXED_RESTAURANT_FEE", "5.0")
    platform_commission = round_half_down(max(
        Decimal("0"),
        min(Decimal(str(fee_raw or 0)), subtotal),
    ))
    total = (
        subtotal
        + Decimal(order.delivery_fee or 0)
        + Decimal(order.flat_usage_fee or 0)
        - Decimal(order.discount_amount or 0)
        - Decimal(order.loyalty_discount or 0)
        + Decimal(order.tip_amount or 0)
        + Decimal(order.debt_charged or 0)
    )
    order.subtotal = subtotal
    order.platform_commission = platform_commission
    order.total = round_half_down(max(total, Decimal("0")))
    if order.payment_method == "cash" and order.delivery_mode in ("own", "pickup"):
        order.restaurant_owes_platform = round_half_down(max(
            platform_commission
            + Decimal(order.flat_usage_fee or 0)
            - Decimal(order.loyalty_discount or 0),
            Decimal("0"),
        ))
    await log_action(
        db, current_user.id, "order.prices_captured", "order", order.id,
        {
            "items": [
                {
                    "order_item_id": str(update.order_item_id),
                    "unit_price": str(items_by_id[str(update.order_item_id)].unit_price),
                }
                for update in updates
            ],
            "subtotal": str(order.subtotal),
            "total": str(order.total),
        },
    )
    await db.commit()
    result = await db.execute(
        select(Order).where(Order.id == order.id).options(selectinload(Order.items))
    )
    order = result.scalar_one()
    ws = _get_ws_manager()
    await ws.notify_order_status(str(order.id), order.status)
    schedule_order_price_update(str(order.id))
    return order_out(order, can_see_refund=bool(current_user.is_superuser))


@router.patch("/{restaurant_id}/orders/{order_id}/status", response_model=OrderOut)
async def update_restaurant_order_status(
    restaurant_id: str,
    order_id: str,
    body: OrderStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, ORDER_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")
    stmt = (
        select(Order)
        .where(Order.id == order_id, Order.restaurant_id == restaurant_id)
        .options(selectinload(Order.items))
    )
    result = await db.execute(stmt)
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if (
        order.payment_method == "transfer"
        and order.payment_status != "approved"
        and body.status in ("confirmed", "preparing", "ready")
        and not current_user.is_superuser
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "El pago por transferencia aún no está confirmado. "
                "El pedido se prepara hasta que se valide el pago."
            ),
        )
    if (
        not current_user.is_superuser
        and order.requires_courier_approval
        and not order.delivery_person_id
        and not order.near_closing
    ):
        raise HTTPException(
            status_code=400,
            detail="Este pedido se mostrará al restaurante cuando un repartidor lo acepte",
        )
    if order.near_closing:
        if body.status not in ("confirmed", "preparing"):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Confirma si aceptas el pedido cerca del cierre. "
                    "Si no lo aceptas, cancélalo."
                ),
            )
        order.near_closing = False
        order.business_confirmation_deadline = None
    if (
        order.status == "awaiting_courier"
        and body.status == "preparing"
        and not order.delivery_person_id
    ):
        raise HTTPException(
            status_code=400,
            detail="Espera a que un repartidor acepte el pedido antes de prepararlo",
        )

    requested = body.status
    if order.prices_pending and requested in ("ready", "in_delivery", "picked_up", "delivered"):
        raise HTTPException(
            status_code=400,
            detail="Captura el precio de los productos con precio abierto antes de avanzar el pedido.",
        )
    try:
        await enforce_scheduled_rules(
            db,
            order,
            restaurant,
            requested,
            accept_early_prep=body.accept_early_prep,
        )
    except ScheduledOrderError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if (
        requested == "confirmed"
        and order.requires_courier_approval
        and order.delivery_mode == "platform"
    ):
        requested = "preparing" if order.delivery_person_id else "awaiting_courier"

    try:
        await enforce_scheduled_rules(
            db,
            order,
            restaurant,
            requested,
            accept_early_prep=body.accept_early_prep,
        )
    except ScheduledOrderError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    order.status = requested
    now = datetime.now(timezone.utc)
    if requested == "awaiting_courier":
        order.awaiting_courier_at = now
        if order.courier_approval_deadline is None:
            timeout_min = await get_approval_timeout_min(db)
            order.courier_approval_deadline = (
                now + timedelta(minutes=timeout_min) if timeout_min > 0 else None
            )
        if order.confirmed_at is None:
            order.confirmed_at = now
    elif requested == "confirmed" and order.confirmed_at is None:
        order.confirmed_at = now
    elif (
        requested == "preparing"
        and order.requires_courier_approval
        and order.confirmed_at is None
    ):
        order.confirmed_at = now
    elif requested == "ready":
        order.ready_at = now
    elif requested == "picked_up" and order.picked_up_at is None:
        order.picked_up_at = now
    elif requested == "delivered" and order.delivered_at is None:
        order.delivered_at = now

    if (
        requested == "ready"
        and order.requires_courier_approval
        and order.delivery_person_id
    ):
        order.status = "in_delivery"
    final_status = order.status

    if final_status == "delivered":
        await award_on_delivery(db, order)
    await db.commit()
    await db.refresh(order)
    ws = _get_ws_manager()
    await ws.notify_order_status(str(order.id), final_status)
    schedule_order_status(str(order.id), final_status)
    if final_status == "awaiting_courier":
        schedule_available_order(str(order.id), False)
    elif final_status in ("confirmed", "preparing"):
        if order.delivery_person_id:
            schedule_courier_preparing(str(order.id))
        elif order.delivery_mode == "platform":
            schedule_available_order(str(order.id), False)
    elif final_status == "ready":
        if order.delivery_person_id:
            schedule_courier_ready(str(order.id))
        elif order.delivery_mode == "platform":
            schedule_available_order(str(order.id), True)
    elif final_status == "in_delivery" and order.requires_courier_approval:
        schedule_courier_ready(str(order.id))
    customer = await db.get(User, order.user_id)
    return order_out(
        order,
        can_see_refund=bool(current_user.is_superuser),
        customer_phone=customer.phone if customer else None,
    )


@router.post(
    "/{restaurant_id}/orders/{order_id}/scheduled-approval",
    response_model=OrderOut,
)
async def scheduled_order_approval(
    restaurant_id: str,
    order_id: str,
    body: ScheduledApprovalRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """El negocio acepta o rechaza un pedido programado fuera de horario."""
    restaurant = await db.scalar(
        select(Restaurant).where(Restaurant.id == restaurant_id)
    )
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, ORDER_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    result = await db.execute(
        select(Order)
        .where(Order.id == order_id, Order.restaurant_id == restaurant_id)
        .options(selectinload(Order.items))
    )
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if (
        not order.scheduled_outside_hours
        or order.scheduled_approval_status != "pending"
    ):
        raise HTTPException(
            status_code=400,
            detail="Este pedido no está esperando aprobación de horario.",
        )
    if order.status in ("delivered", "cancelled", "delivery_failed"):
        raise HTTPException(status_code=400, detail="El pedido ya está cerrado")

    now = datetime.now(timezone.utc)
    if body.accept:
        order.scheduled_approval_status = "accepted"
        order.scheduled_approved_at = now
        order.scheduled_approval_deadline = None
        schedule_customer_scheduled_approved(str(order.id))
    else:
        order.scheduled_approval_status = "rejected"
        order.scheduled_approval_deadline = None
        await apply_cancellation(
            db,
            order,
            actor_id=current_user.id,
            role="admin" if current_user.is_superuser else "restaurant",
            reason=(
                "El negocio no aceptó el pedido programado fuera de horario."
            ),
            now=now,
        )
        schedule_customer_scheduled_rejected(str(order.id))

    await db.commit()
    await db.refresh(order)
    await _get_ws_manager().notify_order_status(str(order.id), order.status)
    schedule_order_status(str(order.id), order.status)
    customer = await db.get(User, order.user_id)
    return order_out(
        order,
        can_see_refund=True,
        customer_phone=customer.phone if customer else None,
    )


@router.post(
    "/{restaurant_id}/orders/{order_id}/request-courier-support",
    response_model=OrderOut,
)
async def request_courier_support(
    restaurant_id: str,
    order_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Un negocio con reparto propio pide apoyo de TuPedidoJR."""
    enabled = (
        await get_setting_value(db, "COURIER_SUPPORT_ENABLED", "false")
    ).lower() == "true"
    if not enabled:
        raise HTTPException(
            status_code=400,
            detail="El apoyo de reparto no está activado.",
        )
    restaurant = await db.scalar(
        select(Restaurant).where(Restaurant.id == restaurant_id)
    )
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, ORDER_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    result = await db.execute(
        select(Order)
        .where(Order.id == order_id, Order.restaurant_id == restaurant_id)
        .options(selectinload(Order.items))
    )
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if order.delivery_mode != "own":
        raise HTTPException(
            status_code=400,
            detail="El pedido no es de reparto propio del negocio.",
        )
    if order.delivery_person_id:
        raise HTTPException(
            status_code=400, detail="El pedido ya tiene repartidor."
        )
    if order.status in ("delivered", "cancelled", "delivery_failed"):
        raise HTTPException(status_code=400, detail="El pedido ya está cerrado")

    try:
        fee = Decimal(
            str(await get_setting_value(db, "COURIER_SUPPORT_FEE", "30.0"))
        ).quantize(Decimal("0.01"))
    except Exception:
        fee = Decimal("30.00")

    now = datetime.now(timezone.utc)
    order.delivery_mode = "platform"
    order.courier_support_requested = True
    order.courier_support_fee = fee
    order.courier_support_requested_at = now
    order.courier_support_alert_at = None
    order.delivery_earnings = fee
    if order.status in ("pending", "confirmed"):
        order.status = "awaiting_courier"
        order.requires_courier_approval = True
        order.awaiting_courier_at = now
        order.courier_approval_deadline = None

    await db.commit()
    await db.refresh(order)
    schedule_available_order(str(order.id), order.status == "ready")
    schedule_order_status(str(order.id), order.status)
    customer = await db.get(User, order.user_id)
    return order_out(
        order,
        can_see_refund=True,
        customer_phone=customer.phone if customer else None,
    )


@router.post("/{restaurant_id}/orders/{order_id}/cancel", response_model=OrderOut)
async def cancel_restaurant_order(
    restaurant_id: str,
    order_id: str,
    body: CancelOrderRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, ORDER_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    result = await db.execute(
        select(Order)
        .where(Order.id == order_id, Order.restaurant_id == restaurant_id)
        .options(selectinload(Order.items))
    )
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    if (
        not current_user.is_superuser
        and order.requires_courier_approval
        and not order.delivery_person_id
        and not order.near_closing
    ):
        raise HTTPException(
            status_code=400,
            detail="Este pedido se mostrará al restaurante cuando un repartidor lo acepte",
        )

    role = "admin" if current_user.is_superuser else "restaurant"
    try:
        if order.parent_order_id:
            from app.services.multi_order_cancellation_service import cancel_suborder

            await cancel_suborder(
                db,
                order,
                actor_id=current_user.id,
                role=role,
                reason=body.reason if body else None,
            )
        else:
            await apply_cancellation(
                db,
                order,
                actor_id=current_user.id,
                role=role,
                reason=body.reason if body else None,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await db.commit()
    result = await db.execute(
        select(Order).where(Order.id == order.id).options(selectinload(Order.items))
    )
    order = result.scalar_one()
    ws = _get_ws_manager()
    await ws.notify_order_status(str(order.id), "cancelled")
    schedule_order_status(str(order.id), "cancelled")
    customer = await db.get(User, order.user_id)
    return order_out(
        order,
        can_see_refund=bool(current_user.is_superuser),
        customer_phone=customer.phone if customer else None,
    )


@router.patch("/{restaurant_id}/profile", response_model=RestaurantOut)
async def update_restaurant_profile(
    restaurant_id: str,
    body: RestaurantProfileUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Restaurant)
        .where(Restaurant.id == restaurant_id)
        .options(selectinload(Restaurant.categories), selectinload(Restaurant.menu))
    )
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    data = body.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(restaurant, field, value)
    if not restaurant.slug:
        restaurant.slug = await _unique_slug(db, _slugify(restaurant.name), restaurant.id)

    await db.commit()
    await db.refresh(restaurant)
    public_cache.clear()
    state = await restaurant_open_state(db, restaurant)
    _apply_open_state(restaurant, state)
    return await _set_effective_commission(db, restaurant)


@router.patch("/{restaurant_id}/commission", response_model=RestaurantOut)
async def update_restaurant_commission(
    restaurant_id: str,
    body: RestaurantCommissionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    result = await db.execute(
        select(Restaurant)
        .where(Restaurant.id == restaurant_id)
        .options(selectinload(Restaurant.categories), selectinload(Restaurant.menu))
    )
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")

    data = body.model_dump(exclude_unset=True)
    if "commission_percentage" in data:
        restaurant.commission_percentage = data["commission_percentage"]
    if "payout_frequency_days" in data:
        restaurant.payout_frequency_days = data["payout_frequency_days"]
    await log_action(
        db, current_user.id, "restaurant.commission", "restaurant", restaurant.id,
        {
            "commission_percentage": str(restaurant.commission_percentage),
            "payout_frequency_days": restaurant.payout_frequency_days,
        },
    )
    await db.commit()
    await db.refresh(restaurant)
    public_cache.clear()
    state = await restaurant_open_state(db, restaurant)
    _apply_open_state(restaurant, state)
    return await _set_effective_commission(db, restaurant)


@router.get("/{restaurant_id}/location")
async def get_restaurant_location(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")
    point = await db.execute(
        text("""
            SELECT ST_Y(location::geometry) AS lat, ST_X(location::geometry) AS lng
            FROM restaurants WHERE id = :rid
        """),
        {"rid": restaurant_id},
    )
    row = point.mappings().first()
    return {
        "id": str(restaurant.id),
        "address": restaurant.address,
        "lat": float(row["lat"]) if row and row["lat"] is not None else None,
        "lng": float(row["lng"]) if row and row["lng"] is not None else None,
    }


@router.patch("/{restaurant_id}/location")
async def update_restaurant_location(
    restaurant_id: str,
    body: RestaurantLocationUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    lat, lng = body.lat, body.lng
    if lat is None or lng is None:
        if not body.street or not body.colonia or not body.postal_code:
            raise HTTPException(
                status_code=400,
                detail="Indica calle, colonia y código postal para ubicar el restaurante",
            )
        results = await geocode_structured(
            street=body.street,
            colonia=body.colonia,
            postalcode=body.postal_code,
            city=body.city,
            state=body.state,
        )
        if not results:
            raise HTTPException(
                status_code=400,
                detail="No se encontró la dirección. Revisa calle, colonia y C.P.",
            )
        lat, lng = results[0]["lat"], results[0]["lng"]

    restaurant.location = f"SRID=4326;POINT({lng} {lat})"
    if body.address:
        restaurant.address = body.address
    elif body.street and body.colonia and body.postal_code:
        restaurant.address = (
            f"{body.street}, {body.colonia}, {body.city}, {body.state}, "
            f"C.P. {body.postal_code}"
        )
    await db.commit()
    await db.refresh(restaurant)
    return {
        "id": str(restaurant.id),
        "address": restaurant.address,
        "lat": float(lat),
        "lng": float(lng),
    }


@router.get("/{restaurant_id}/earnings", response_model=EarningsOut)
async def restaurant_earnings(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, FINANCE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")
    stmt = (
        select(Order)
        .where(
            Order.restaurant_id == restaurant_id,
            Order.status.in_(["delivered", "in_delivery", "picked_up"]),
        )
        .order_by(Order.placed_at.desc())
    )
    result = await db.execute(stmt)
    orders = result.scalars().all()

    lodging_result = await db.execute(
        select(RentalBooking)
        .where(
            RentalBooking.restaurant_id == restaurant_id,
            RentalBooking.booking_kind == "lodging",
        )
        .order_by(RentalBooking.start_at.desc())
    )
    lodging_rows = lodging_result.scalars().all()
    lodging_total_sales = Decimal("0")
    lodging_total_client_fees = Decimal("0")
    lodging_total_business_fees = Decimal("0")
    lodging_total_net = Decimal("0")
    lodging_credit_pending = Decimal("0")
    lodging_business_debt = Decimal("0")
    lodging_items: list[EarningsLodgingItem] = []
    for booking in lodging_rows:
        subtotal = sum(((item.subtotal or Decimal("0")) for item in booking.items), Decimal("0"))
        subtotal += sum(((extra.subtotal or Decimal("0")) for extra in booking.extras), Decimal("0"))
        platform_fee = booking.platform_fee or Decimal("0")
        business_fee = booking.business_fee or Decimal("0")
        client_fee = max(platform_fee - business_fee, Decimal("0"))
        net = (subtotal - business_fee).quantize(Decimal("0.01"))
        if booking.status not in ("cancelled", "no_show"):
            lodging_total_sales += subtotal
            lodging_total_client_fees += client_fee
            lodging_total_business_fees += business_fee
            lodging_total_net += net
        if booking.status == "checked_out" and not booking.lodging_payout_settled:
            lodging_credit_pending += booking.business_credit or Decimal("0")
            lodging_business_debt += booking.business_debt or Decimal("0")
        lodging_items.append(EarningsLodgingItem(
            id=booking.id,
            start_at=booking.start_at,
            end_at=booking.end_at,
            client_name=booking.client_name,
            subtotal=subtotal,
            platform_fee=platform_fee,
            client_fee=client_fee,
            business_fee=business_fee,
            net=net,
            payment_method=booking.payment_method or "cash",
            payment_status=booking.payment_status,
            status=booking.status,
        ))

    total_orders = len(orders)
    total_subtotal = Decimal("0")
    total_commission = Decimal("0")
    total_flat_fees = Decimal("0")
    total_delivery_fees = Decimal("0")
    total_collected_cash = Decimal("0")
    total_collected_transfer = Decimal("0")
    for o in orders:
        total_subtotal += o.subtotal
        total_commission += o.platform_commission
        total_flat_fees += o.flat_usage_fee
        total_delivery_fees += o.delivery_fee
        if o.payment_method == "cash" and o.status == "delivered":
            total_collected_cash += o.total
        elif o.payment_method in ("transfer", "mp") and o.status == "delivered" and is_order_settleable(o):
            total_collected_transfer += o.total

    # Agreed financial model: the restaurant only absorbs the platform commission.
    # The flat usage fee is charged to the customer and belongs to the platform.
    own_extra = sum(
        ((o.delivery_fee or Decimal("0")) + (o.tip_amount or Decimal("0")))
        for o in orders
        if o.status != "cancelled" and o.delivery_mode == "own"
    )
    net_earned = total_subtotal - total_commission + own_extra

    def _net(order: Order) -> Decimal:
        base = (order.subtotal or Decimal("0")) - (order.platform_commission or Decimal("0"))
        if order.delivery_mode == "own":
            base += (order.delivery_fee or Decimal("0")) + (order.tip_amount or Decimal("0"))
        return base

    # Payouts can only be requested for orders that have actually been delivered
    # and whose money is already held by the platform (cash delivered or
    # transfer confirmed).
    delivered_orders = [
        o for o in orders
        if o.status == "delivered" and not o.restaurant_paid_with_advance
    ]
    settleable_orders = [o for o in delivered_orders if is_order_settleable(o)]
    payable_orders = [
        o for o in settleable_orders
        if not (o.delivery_mode in ("own", "pickup") and o.payment_method == "cash")
    ]
    pending_confirmation = sum(
        (_net(o) for o in delivered_orders if not is_order_settleable(o)),
        Decimal("0"),
    )
    payable_net = sum((_net(o) for o in payable_orders), Decimal("0"))
    restaurant_debt = sum(
        (o.restaurant_owes_platform or Decimal("0"))
        for o in settleable_orders
        if o.delivery_mode in ("own", "pickup")
        and o.payment_method == "cash"
        and not o.restaurant_charge_settled
    )
    loyalty_credit = sum(
        (
            max(
                (o.loyalty_discount or Decimal("0"))
                - (o.platform_commission or Decimal("0"))
                - (o.flat_usage_fee or Decimal("0")),
                Decimal("0"),
            )
            for o in settleable_orders
            if o.delivery_mode in ("own", "pickup")
            and o.payment_method == "cash"
            and not o.restaurant_charge_settled
        ),
        Decimal("0"),
    )

    payouts_result = await db.execute(
        select(RestaurantPayout).where(RestaurantPayout.restaurant_id == restaurant_id)
    )
    restaurant_payouts = payouts_result.scalars().all()
    total_paid = sum(
        (p.net_payout or Decimal("0"))
        for p in restaurant_payouts
        if p.status in ("paid", "confirmed")
    )
    total_pending_payouts = sum(
        (p.net_payout or Decimal("0"))
        for p in restaurant_payouts
        if p.status == "pending"
    )
    already_requested = sum(
        (p.net_payout or Decimal("0"))
        for p in restaurant_payouts
        if p.status != "cancelled"
    )
    payable_net += lodging_credit_pending
    restaurant_debt += lodging_business_debt
    available_for_payout = payable_net + loyalty_credit - already_requested - restaurant_debt
    if available_for_payout < Decimal("0"):
        available_for_payout = Decimal("0")

    pending_from_platform = payable_net + loyalty_credit - total_paid
    if pending_from_platform < Decimal("0"):
        pending_from_platform = Decimal("0")
    due_to_platform = lodging_business_debt

    items = [
        EarningsOrderItem(
            id=o.id,
            placed_at=o.placed_at,
            subtotal=o.subtotal,
            delivery_fee=o.delivery_fee,
            total=o.total,
            platform_commission=o.platform_commission,
            flat_usage_fee=o.flat_usage_fee,
            payment_method=o.payment_method,
            status=o.status,
        )
        for o in orders
    ]

    return EarningsOut(
        total_orders=total_orders,
        total_subtotal=total_subtotal,
        total_commission=total_commission,
        total_flat_fees=total_flat_fees,
        total_delivery_fees=total_delivery_fees,
        total_collected_cash=total_collected_cash,
        total_collected_transfer=total_collected_transfer,
        net_earned=net_earned,
        total_paid=total_paid,
        total_pending_payouts=total_pending_payouts,
        available_for_payout=available_for_payout,
        pending_from_platform=pending_from_platform,
        due_to_platform=due_to_platform,
        pending_confirmation=pending_confirmation,
        restaurant_debt=restaurant_debt,
        loyalty_credit=loyalty_credit,
        lodging_total_sales=lodging_total_sales.quantize(Decimal("0.01")),
        lodging_total_client_fees=lodging_total_client_fees.quantize(Decimal("0.01")),
        lodging_total_business_fees=lodging_total_business_fees.quantize(Decimal("0.01")),
        lodging_total_net=lodging_total_net.quantize(Decimal("0.01")),
        lodging_pending_settlement=max(
            lodging_credit_pending - lodging_business_debt, Decimal("0")
        ).quantize(Decimal("0.01")),
        lodging_credit_pending=lodging_credit_pending.quantize(Decimal("0.01")),
        lodging_business_debt=lodging_business_debt.quantize(Decimal("0.01")),
        lodging_bookings=lodging_items,
        orders=items,
    )


@router.get("/{restaurant_id}/affiliation-proof")
async def get_affiliation_proof(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No puedes ver esta afiliación")
    latest = await db.execute(
        select(ReceiptValidation)
        .where(
            ReceiptValidation.entity_type == "affiliation_payment",
            ReceiptValidation.entity_id == restaurant.id,
        )
        .order_by(ReceiptValidation.created_at.desc())
        .limit(1)
    )
    record = latest.scalar_one_or_none()
    return {
        "fee": str(await affiliation_fee(db)),
        "plans": await affiliation_plans(db),
        "expires_at": restaurant.affiliation_expires_at.isoformat() if restaurant.affiliation_expires_at else None,
        "status": record.status if record else None,
        "plan_months": record.plan_months if record else None,
        "payment_method": restaurant.affiliation_payment_method,
        "selected_plan_months": restaurant.affiliation_plan_months,
        "payment_requested_at": (
            restaurant.affiliation_payment_requested_at.isoformat()
            if restaurant.affiliation_payment_requested_at else None
        ),
        "confidence": record.confidence if record else None,
        "summary": record.summary if record else None,
        "issues": record.issues if record else [],
        "file_url": record.file_url if record else None,
        "created_at": record.created_at.isoformat() if record and record.created_at else None,
        "bank_name": (await get_setting_value(db, "BANK_NAME", "")).strip(),
        "bank_holder": (await get_setting_value(db, "BANK_ACCOUNT_HOLDER", "")).strip(),
        "bank_clabe": (await get_setting_value(db, "BANK_CLABE", "")).strip(),
    }


@router.patch("/{restaurant_id}/affiliation-method")
async def set_affiliation_method(
    restaurant_id: str,
    body: AffiliationMethod,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No puedes editar esta afiliación")
    if body.months not in (1, 3, 6, 12):
        raise HTTPException(status_code=400, detail="Elige un plan de 1, 3, 6 o 12 meses")
    restaurant.affiliation_payment_method = body.method
    restaurant.affiliation_plan_months = body.months
    restaurant.affiliation_payment_requested_at = (
        datetime.now(timezone.utc) if body.method == "cash" else None
    )
    await db.commit()
    return {
        "method": restaurant.affiliation_payment_method,
        "months": restaurant.affiliation_plan_months,
        "requested_at": (
            restaurant.affiliation_payment_requested_at.isoformat()
            if restaurant.affiliation_payment_requested_at else None
        ),
    }


@router.post("/{restaurant_id}/affiliation-proof")
async def upload_affiliation_proof(
    restaurant_id: str,
    body: AffiliationProof,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, MANAGE_ROLES):
        raise HTTPException(status_code=403, detail="No puedes editar esta afiliación")
    if body.months not in (1, 3, 6, 12):
        raise HTTPException(status_code=400, detail="Elige un plan de 1, 3, 6 o 12 meses")
    amount = await affiliation_price(db, body.months)
    schedule_affiliation_validation(str(restaurant.id), body.proof_url.strip(), body.months)
    return {
        "status": "review",
        "months": body.months,
        "amount": str(amount),
        "message": "Recibimos tu comprobante. La plataforma lo está validando.",
    }


@router.get("/{restaurant_id}/payouts", response_model=list[RestaurantPayoutOut])
async def restaurant_payouts(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, FINANCE_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    result = await db.execute(
        select(RestaurantPayout)
        .where(RestaurantPayout.restaurant_id == restaurant_id)
        .order_by(RestaurantPayout.created_at.desc())
    )
    return result.scalars().all()


@router.post("/{restaurant_id}/request-payout", response_model=RestaurantPayoutOut)
async def request_restaurant_payout(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
    restaurant = result.scalar_one_or_none()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurante no encontrado")
    if not await have_role(db, restaurant.id, current_user, OWNER_ROLES):
        raise HTTPException(status_code=403, detail="No eres dueño de este restaurante")

    from app.services.payout_service import create_restaurant_payout

    try:
        payout = await create_restaurant_payout(db, restaurant.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_admin_payout_request("restaurant", restaurant.name, payout.net_payout)
    return payout
