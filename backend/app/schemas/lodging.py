from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


class LodgingUnitIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    price: Decimal = Field(default=Decimal("0"), ge=0)
    stock: int = Field(default=1, ge=1, le=999)
    capacity_adults: int = Field(default=2, ge=1, le=50)
    capacity_children: int = Field(default=0, ge=0, le=50)
    bedrooms: int = Field(default=1, ge=0, le=50)
    bathrooms: int = Field(default=1, ge=0, le=50)
    beds: int = Field(default=1, ge=1, le=100)
    amenities: list[str] = []
    min_nights: int = Field(default=1, ge=1, le=365)
    check_in_time: time = time(15, 0)
    check_out_time: time = time(12, 0)
    cleaning_fee: Decimal = Field(default=Decimal("0"), ge=0)
    security_deposit: Decimal = Field(default=Decimal("0"), ge=0)
    weekend_price: Decimal | None = Field(default=None, ge=0)
    image_url: str | None = None
    is_active: bool = True
    sort_order: int = 0


class LodgingUnitUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    price: Decimal | None = Field(default=None, ge=0)
    stock: int | None = Field(default=None, ge=1, le=999)
    capacity_adults: int | None = Field(default=None, ge=1, le=50)
    capacity_children: int | None = Field(default=None, ge=0, le=50)
    bedrooms: int | None = Field(default=None, ge=0, le=50)
    bathrooms: int | None = Field(default=None, ge=0, le=50)
    beds: int | None = Field(default=None, ge=1, le=100)
    amenities: list[str] | None = None
    min_nights: int | None = Field(default=None, ge=1, le=365)
    check_in_time: time | None = None
    check_out_time: time | None = None
    cleaning_fee: Decimal | None = Field(default=None, ge=0)
    security_deposit: Decimal | None = Field(default=None, ge=0)
    weekend_price: Decimal | None = Field(default=None, ge=0)
    image_url: str | None = None
    is_active: bool | None = None
    sort_order: int | None = None


class LodgingUnitOut(BaseModel):
    id: UUID
    restaurant_id: UUID
    name: str
    description: str | None
    price: Decimal
    stock: int
    capacity_adults: int
    capacity_children: int
    bedrooms: int
    bathrooms: int
    beds: int
    amenities: list[str] = []
    min_nights: int
    check_in_time: time
    check_out_time: time
    cleaning_fee: Decimal
    security_deposit: Decimal
    weekend_price: Decimal | None = None
    image_url: str | None
    is_active: bool
    sort_order: int


class LodgingSearchItem(BaseModel):
    id: UUID
    name: str
    description: str | None
    slug: str | None = None
    lodging_type: str
    neighborhood: str | None
    landmark: str | None
    address: str
    phone: str | None
    logo_url: str | None
    rating: Decimal
    latitude: float | None = None
    longitude: float | None = None
    amenities: list[str] = []
    units_count: int
    price_from: Decimal
    available_units: int | None = None
    stay_total: Decimal | None = None


class LodgingRateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    start_date: date
    end_date: date
    price_per_night: Decimal = Field(ge=0)
    min_nights: int | None = Field(default=None, ge=1, le=365)


class LodgingRateOut(BaseModel):
    id: UUID
    unit_id: UUID
    name: str
    start_date: date
    end_date: date
    price_per_night: Decimal
    min_nights: int | None = None


class LodgingExtraIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    price: Decimal = Field(default=Decimal("0"), ge=0)
    charge_type: str = Field(default="stay", pattern="^(stay|night|guest)$")
    unit_id: UUID | None = None
    is_active: bool = True
    sort_order: int = 0


class LodgingExtraUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    price: Decimal | None = Field(default=None, ge=0)
    charge_type: str | None = Field(default=None, pattern="^(stay|night|guest)$")
    unit_id: UUID | None = None
    is_active: bool | None = None
    sort_order: int | None = None


class LodgingExtraOut(BaseModel):
    id: UUID
    restaurant_id: UUID
    unit_id: UUID | None
    name: str
    description: str | None
    price: Decimal
    charge_type: str
    is_active: bool
    sort_order: int


class LodgingExtraSelectionIn(BaseModel):
    extra_id: UUID
    quantity: int = Field(default=1, ge=1, le=99)


class LodgingReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=1000)
    photos: list[str] = Field(default_factory=list, max_length=6)


class LodgingReviewOut(BaseModel):
    id: UUID
    rating: int
    comment: str | None = None
    photos: list[str] = Field(default_factory=list)
    reply: str | None = None
    replied_at: datetime | None = None
    attended_at: datetime | None = None
    author: str
    unit_name: str | None = None
    created_at: datetime


class LodgingReviewReplyIn(BaseModel):
    reply: str = Field(min_length=2, max_length=1000)


class LodgingNightRate(BaseModel):
    date: date
    price: Decimal
    label: str | None = None


class LodgingAvailabilityUnit(BaseModel):
    unit: LodgingUnitOut
    available: bool
    available_quantity: int
    nights: int
    nightly_total: Decimal
    cleaning_fee: Decimal
    subtotal: Decimal
    security_deposit: Decimal
    average_nightly: Decimal = Decimal("0")
    nightly_breakdown: list[LodgingNightRate] = []


class LodgingAvailabilityOut(BaseModel):
    restaurant_id: UUID
    check_in: date
    check_out: date
    nights: int
    guests: int
    units: list[LodgingAvailabilityUnit]


class LodgingBookingIn(BaseModel):
    unit_id: UUID
    quantity: int = Field(default=1, ge=1, le=99)
    check_in: date
    check_out: date
    adults: int = Field(default=2, ge=1, le=50)
    children: int = Field(default=0, ge=0, le=50)
    client_name: str = Field(min_length=1, max_length=120)
    client_phone: str | None = Field(default=None, max_length=25)
    payment_mode: str = Field(default="cash", pattern="^(cash|deposit|full)$")
    payment_method: str = Field(default="cash", pattern="^(cash|transfer|mercadopago)$")
    proof_url: str | None = None
    coupon_code: str | None = Field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=1000)
    arrival_time: str | None = Field(default=None, max_length=10)
    extras: list[LodgingExtraSelectionIn] = []
    accept_terms: bool = False


class LodgingBookingItemOut(BaseModel):
    id: UUID
    unit_id: UUID | None
    name: str
    quantity: int
    unit_price: Decimal
    nights: int
    start_at: datetime
    end_at: datetime
    subtotal: Decimal


class LodgingBookingExtraOut(BaseModel):
    id: UUID
    extra_id: UUID | None
    name: str
    price: Decimal
    charge_type: str
    quantity: int
    subtotal: Decimal


class LodgingBookingOut(BaseModel):
    id: UUID
    restaurant_id: UUID
    restaurant_name: str | None = None
    client_name: str
    client_phone: str | None
    start_at: datetime
    end_at: datetime
    status: str
    booking_kind: str = "lodging"
    is_block: bool = False
    adults: int = 1
    children: int = 0
    payment_mode: str
    payment_method: str = "cash"
    payment_status: str
    deposit_amount: Decimal = Decimal("0")
    deposit_percent: Decimal = Decimal("0")
    online_amount: Decimal = Decimal("0")
    cash_due: Decimal = Decimal("0")
    business_credit: Decimal = Decimal("0")
    business_debt: Decimal = Decimal("0")
    platform_fee: Decimal = Decimal("0")
    business_fee: Decimal = Decimal("0")
    coupon_code: str | None = None
    discount_amount: Decimal = Decimal("0")
    proof_url: str | None = None
    receipt_status: str = "none"
    notes: str | None = None
    arrival_time: str | None = None
    items: list[LodgingBookingItemOut] = []
    extras: list[LodgingBookingExtraOut] = []
    refund_amount: Decimal = Decimal("0")
    review_rating: int | None = None
    review_comment: str | None = None


class LodgingStatusUpdate(BaseModel):
    status: str = Field(pattern="^(confirmed|checked_in|checked_out|cancelled|no_show)$")


class LodgingBlockIn(BaseModel):
    unit_id: UUID
    check_in: date
    check_out: date
    quantity: int = Field(default=1, ge=1, le=99)
    notes: str | None = Field(default=None, max_length=300)
