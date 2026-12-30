from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field

from app.schemas.common import GeoPoint


class MenuCategoryOut(BaseModel):
    id: UUID
    name: str
    sort_order: int

    class Config:
        from_attributes = True


class MenuItemOut(BaseModel):
    id: UUID
    category_id: UUID | None
    name: str
    description: str | None
    price: Decimal
    price_on_request: bool = False
    open_price: bool = False
    price_note: str | None = None
    image_url: str | None
    is_available: bool
    is_upsell: bool = False
    preparation_time_min: int | None
    external_sku: str | None = None
    stock_quantity: int | None = None
    low_stock_threshold: int = 0
    option_groups: list["MenuOptionGroupOut"] = []

    class Config:
        from_attributes = True


class MenuOptionOut(BaseModel):
    id: UUID
    name: str
    price_delta: Decimal
    is_available: bool
    can_be_alone: bool = True
    sort_order: int

    class Config:
        from_attributes = True


class MenuOptionGroupOut(BaseModel):
    id: UUID
    name: str
    selection_type: str
    pricing_mode: str = "delta"
    is_required: bool
    min_selections: int
    max_selections: int
    sort_order: int
    options: list[MenuOptionOut] = []

    class Config:
        from_attributes = True


class MenuOptionIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    price_delta: Decimal = Field(default=Decimal("0"), ge=0)
    is_available: bool = True
    can_be_alone: bool = True
    sort_order: int = 0


class MenuOptionGroupIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    selection_type: str = Field(default="single", pattern="^(single|multiple)$")
    pricing_mode: str = Field(default="delta", pattern="^(delta|max|replace)$")
    is_required: bool = False
    min_selections: int = Field(default=0, ge=0, le=20)
    max_selections: int = Field(default=1, ge=1, le=20)
    sort_order: int = 0
    options: list[MenuOptionIn] = []


class MenuItemOptionsUpdate(BaseModel):
    groups: list[MenuOptionGroupIn] = []


class MenuItemCreate(BaseModel):
    category_id: str | None = None
    name: str = Field(..., min_length=1, max_length=150)
    description: str | None = None
    price: Decimal = Field(..., ge=0)
    price_on_request: bool = False
    open_price: bool = False
    price_note: str | None = Field(default=None, max_length=100)
    image_url: str | None = None
    is_upsell: bool = False
    preparation_time_min: int | None = None
    stock_quantity: int | None = Field(default=None, ge=0)
    low_stock_threshold: int = Field(default=0, ge=0)


class MenuItemAvailabilityUpdate(BaseModel):
    is_available: bool


class MenuItemUpdate(BaseModel):
    category_id: str | None = None
    name: str | None = Field(default=None, min_length=1, max_length=150)
    description: str | None = None
    price: Decimal | None = Field(default=None, ge=0)
    price_on_request: bool | None = None
    open_price: bool | None = None
    price_note: str | None = Field(default=None, max_length=100)
    preparation_time_min: int | None = None
    is_available: bool | None = None
    is_upsell: bool | None = None
    stock_quantity: int | None = Field(default=None, ge=0)
    low_stock_threshold: int | None = Field(default=None, ge=0)


class MenuItemsBulkDelete(BaseModel):
    item_ids: list[UUID] = Field(..., min_length=1, max_length=500)


class CategoryCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)


class AffiliationProof(BaseModel):
    proof_url: str = Field(min_length=1)
    months: int = Field(default=12, ge=1, le=12)


class AffiliationMethod(BaseModel):
    method: str = Field(pattern="^(transfer|cash)$")
    months: int = Field(default=12, ge=1, le=12)


class RestaurantOut(BaseModel):
    id: UUID
    owner_id: UUID
    name: str
    description: str | None
    cuisine: str | None = None
    slug: str | None = None
    public_page_enabled: bool = True
    delivery_mode: str = "platform"
    delivery_enabled: bool = True
    business_type: str = "restaurant"
    lodging_type: str | None = None
    neighborhood: str | None = None
    landmark: str | None = None
    catalog_enabled: bool = True
    inventory_enabled: bool = False
    accepts_custom_requests: bool = True
    appointments_enabled: bool = False
    pickup_enabled: bool = False
    effective_commission_percentage: Decimal = Decimal("0")
    affiliated: bool = False
    affiliation_expires_at: date | None = None
    affiliation_days_left: int | None = None
    affiliation_payment_method: str = "transfer"
    affiliation_plan_months: int = 12
    affiliation_payment_requested_at: datetime | None = None
    reservations_enabled: bool = True
    reservation_deposit_percent: Decimal = Decimal("20")
    reservation_min_advance_min: int = 120
    reservation_late_tolerance_min: int = 60
    status: str = "active"
    viewer_role: str | None = None
    address: str
    show_address: bool = True
    phone: str | None
    logo_url: str | None
    is_open: bool
    rating: Decimal
    delivery_radius_m: int
    delivery_fee: Decimal
    is_open_now: bool | None = None
    open_message: str | None = None
    sales_paused: bool = False
    sales_paused_until: datetime | None = None
    sales_pause_reason: str | None = None
    closure_active: bool = False
    closure_until: str | None = None
    today_hours: list[dict] = []
    categories: list[MenuCategoryOut] = []
    menu: list[MenuItemOut] = []

    class Config:
        from_attributes = True


class RestaurantListItem(BaseModel):
    id: UUID
    name: str
    description: str | None
    cuisine: str | None = None
    slug: str | None = None
    delivery_mode: str = "platform"
    business_type: str = "restaurant"
    lodging_type: str | None = None
    neighborhood: str | None = None
    landmark: str | None = None
    catalog_enabled: bool = True
    accepts_custom_requests: bool = True
    appointments_enabled: bool = False
    appointments_enabled: bool = False
    pickup_enabled: bool = False
    logo_url: str | None
    is_open: bool
    rating: Decimal
    delivery_fee: Decimal
    distance_m: float | None = None
    is_open_now: bool | None = None
    open_message: str | None = None
    sales_paused: bool = False
    sales_paused_until: datetime | None = None
    sales_pause_reason: str | None = None
    closure_active: bool = False
    closure_until: str | None = None
    estimated_delivery_fee: Decimal | None = None
    show_address: bool = True

    class Config:
        from_attributes = True


class ScheduleEntry(BaseModel):
    day_of_week: int = Field(..., ge=0, le=6)
    open_time: str = Field(..., pattern=r"^\d{2}:\d{2}$")
    close_time: str = Field(..., pattern=r"^\d{2}:\d{2}$")
    is_closed: bool = False


class RestaurantScheduleUpdate(BaseModel):
    entries: list[ScheduleEntry] = []


class ClosureCreate(BaseModel):
    start_date: date
    end_date: date
    reason: str | None = Field(default=None, max_length=120)


class ClosureOut(BaseModel):
    id: UUID
    start_date: date
    end_date: date
    reason: str | None = None

    class Config:
        from_attributes = True


class RestaurantOpenStatus(BaseModel):
    restaurant_id: UUID
    is_open_now: bool
    message: str
    sales_paused: bool = False
    sales_paused_until: datetime | None = None
    sales_pause_reason: str | None = None
    closure_active: bool = False
    closure_until: str | None = None
    today_hours: list[dict] = []
    has_schedule: bool = False
    next_open_at: str | None = None
    timezone: str = "America/Mexico_City"


class RestaurantSalesPauseRequest(BaseModel):
    duration_minutes: int | None = Field(default=None, ge=5, le=720)
    reason: str | None = Field(default=None, max_length=120)


class RestaurantSalesPauseOut(BaseModel):
    restaurant_id: UUID
    sales_paused: bool
    sales_paused_until: datetime | None = None
    sales_pause_reason: str | None = None
    message: str


class EarningsOrderItem(BaseModel):
    id: UUID
    placed_at: datetime
    subtotal: Decimal
    delivery_fee: Decimal
    total: Decimal
    platform_commission: Decimal
    flat_usage_fee: Decimal
    payment_method: str
    status: str
    delivery_mode: str = "platform"


class EarningsLodgingItem(BaseModel):
    id: UUID
    start_at: datetime
    end_at: datetime
    client_name: str
    subtotal: Decimal
    platform_fee: Decimal
    client_fee: Decimal
    business_fee: Decimal
    net: Decimal
    payment_method: str
    payment_status: str
    status: str


class EarningsOut(BaseModel):
    total_orders: int
    total_subtotal: Decimal
    total_commission: Decimal
    total_flat_fees: Decimal
    total_delivery_fees: Decimal
    total_collected_cash: Decimal
    total_collected_transfer: Decimal
    net_earned: Decimal
    total_paid: Decimal
    total_pending_payouts: Decimal
    available_for_payout: Decimal
    pending_from_platform: Decimal
    due_to_platform: Decimal
    pending_confirmation: Decimal = Decimal("0")
    restaurant_debt: Decimal = Decimal("0")
    loyalty_credit: Decimal = Decimal("0")
    lodging_total_sales: Decimal = Decimal("0")
    lodging_total_client_fees: Decimal = Decimal("0")
    lodging_total_business_fees: Decimal = Decimal("0")
    lodging_total_net: Decimal = Decimal("0")
    lodging_pending_settlement: Decimal = Decimal("0")
    lodging_credit_pending: Decimal = Decimal("0")
    lodging_business_debt: Decimal = Decimal("0")
    lodging_bookings: list[EarningsLodgingItem] = []
    orders: list[EarningsOrderItem]


class RestaurantProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=1000)
    cuisine: str | None = Field(default=None, max_length=100)
    phone: str | None = Field(default=None, max_length=20)
    lodging_type: str | None = Field(default=None, pattern="^(hotel|house|cabin|apartment|room)$")
    neighborhood: str | None = Field(default=None, max_length=120)
    landmark: str | None = Field(default=None, max_length=200)
    is_open: bool | None = None
    public_page_enabled: bool | None = None
    show_address: bool | None = None
    delivery_mode: str | None = Field(default=None, pattern="^(platform|own)$")
    delivery_enabled: bool | None = None
    pickup_enabled: bool | None = None
    catalog_enabled: bool | None = None
    inventory_enabled: bool | None = None
    accepts_custom_requests: bool | None = None
    reservations_enabled: bool | None = None
    reservation_deposit_percent: Decimal | None = Field(default=None, ge=0, le=100)
    reservation_min_advance_min: int | None = Field(default=None, ge=15, le=10080)
    reservation_late_tolerance_min: int | None = Field(default=None, ge=0, le=240)


class RestaurantCommissionUpdate(BaseModel):
    commission_percentage: Decimal | None = Field(default=None, ge=0, le=100)
    payout_frequency_days: int | None = Field(default=None, ge=0, le=90)


class RestaurantRegistrationCreate(BaseModel):
    owner_name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=20)
    password: str = Field(..., min_length=8, max_length=128)
    restaurant_name: str = Field(..., min_length=2, max_length=150)
    cuisine: str | None = Field(default=None, max_length=100)
    business_type: str = Field(default="restaurant", pattern="^(restaurant|store|pharmacy|grocery|hardware|services|rental|lodging|other)$")
    address: str = Field(..., min_length=5)
    lat: float
    lng: float
    lodging_type: str | None = Field(default=None, pattern="^(hotel|house|cabin|apartment|room)$")
    neighborhood: str | None = Field(default=None, max_length=120)
    landmark: str | None = Field(default=None, max_length=200)
    # Honeypot: los humanos lo dejan vacío.
    website: str | None = Field(default=None, max_length=200)


class RestaurantRegistrationOut(BaseModel):
    id: UUID
    name: str
    cuisine: str | None = None
    business_type: str = "restaurant"
    address: str
    phone: str | None = None
    status: str
    owner_name: str
    owner_email: str
    created_at: datetime
    rejection_reason: str | None = None
    affiliation_expires_at: date | None = None

    class Config:
        from_attributes = True


class RestaurantApprovalRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class TeamMemberCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    role: str = Field(default="staff", pattern="^(manager|staff|cashier|kitchen)$")


class TeamMemberOut(BaseModel):
    id: UUID
    user_id: UUID
    name: str
    email: str
    role: str
    is_active: bool
    created_at: datetime


class TeamMemberUpdate(BaseModel):
    role: str | None = Field(default=None, pattern="^(manager|staff|cashier|kitchen)$")
    is_active: bool | None = None


class RestaurantLocationUpdate(BaseModel):
    street: str | None = None
    colonia: str | None = None
    postal_code: str | None = None
    city: str = "Santa Cruz de Juventino Rosas"
    state: str = "Guanajuato"
    address: str | None = None
    lat: float | None = None
    lng: float | None = None


class RestaurantPayoutOut(BaseModel):
    id: UUID
    restaurant_id: UUID
    period_start: date
    period_end: date
    orders_count: int
    total_subtotal: Decimal
    total_commission: Decimal
    total_flat_fees: Decimal
    net_payout: Decimal
    status: str
    paid_at: datetime | None
    confirmed_at: datetime | None
    notes: str | None

    class Config:
        from_attributes = True


MenuItemOut.model_rebuild()

