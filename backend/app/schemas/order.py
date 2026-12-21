from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.common import GeoPoint


class OrderItemCreate(BaseModel):
    menu_item_id: str
    quantity: int = Field(..., ge=1, le=99)
    notes: str | None = None
    option_ids: list[str] = Field(default_factory=list)


class OrderCreate(BaseModel):
    restaurant_id: str
    items: list[OrderItemCreate] = Field(..., min_length=1)
    delivery_address: str | None = Field(default=None, min_length=5)
    delivery_location: GeoPoint | None = None
    notes: str | None = None
    coupon_code: str | None = None
    payment_method: str = "cash"
    tip_amount: Decimal = Field(default=Decimal("0"), ge=0, le=1000)
    scheduled_for: datetime | None = None
    points_to_redeem: int = Field(default=0, ge=0, le=100000)
    fulfillment_type: str = Field(default="delivery", pattern="^(delivery|pickup)$")
    refund_account_holder: str | None = Field(default=None, max_length=150)
    appointment_id: str | None = None
    refund_bank: str | None = Field(default=None, max_length=100)
    refund_clabe: str | None = Field(default=None, max_length=18)
    debt_payment_mode: str | None = Field(default=None, pattern="^(full|installments)$")
    recharge_company: str | None = Field(default=None, max_length=40)
    recharge_phone: str | None = Field(default=None, max_length=20)
    recharge_product_code: str | None = Field(default=None, max_length=30)
    recharge_product_description: str | None = Field(default=None, max_length=200)
    recharge_kind: str | None = Field(default=None, max_length=20)
    recharge_amount: Decimal = Field(default=Decimal("0"), ge=0)
    no_courier_action: str | None = Field(
        default=None, pattern="^(wait|pickup)$"
    )
    delivery_street: str | None = Field(default=None, max_length=300)
    delivery_neighborhood: str | None = Field(default=None, max_length=120)
    delivery_postal_code: str | None = Field(default=None, max_length=10)
    pin_confirmed: bool = False
    cart_token: str | None = Field(default=None, max_length=64)


class OrderAddressCheckIn(BaseModel):
    street: str | None = Field(default=None, max_length=300)
    neighborhood: str | None = Field(default=None, max_length=120)
    postal_code: str | None = Field(default=None, max_length=10)
    full_address: str | None = Field(default=None, max_length=600)
    lat: float
    lng: float
    pin_confirmed: bool = False


class OrderAddressCheckOut(BaseModel):
    status: str
    message: str = ""
    distance_m: float | None = None
    geocoded_lat: float | None = None
    geocoded_lng: float | None = None


class OrderItemOptionOut(BaseModel):
    option_id: UUID | None = None
    name: str
    group_name: str
    price_delta: Decimal
    portion: Decimal = Decimal("1.0")

    class Config:
        from_attributes = True


class OrderItemOut(BaseModel):
    id: UUID
    menu_item_id: UUID | None = None
    name: str
    quantity: int
    unit_price: Decimal
    subtotal: Decimal
    price_pending: bool = False
    open_price: bool = False
    notes: str | None
    options: list[OrderItemOptionOut] = []

    class Config:
        from_attributes = True


class OrderItemPriceUpdate(BaseModel):
    order_item_id: UUID
    unit_price: Decimal = Field(..., ge=0)


class OrderPricesUpdate(BaseModel):
    items: list[OrderItemPriceUpdate]


class OrderOut(BaseModel):
    id: UUID
    user_id: UUID
    restaurant_id: UUID
    parent_order_id: UUID | None = None
    appointment_id: UUID | None = None
    delivery_person_id: UUID | None
    status: str
    prices_pending: bool = False
    subtotal: Decimal
    delivery_fee: Decimal
    total: Decimal
    recharge_company: str | None = None
    recharge_phone: str | None = None
    recharge_product_code: str | None = None
    recharge_product_description: str | None = None
    recharge_kind: str | None = None
    recharge_amount: Decimal = Decimal("0")
    recharge_fee: Decimal = Decimal("0")
    recharge_status: str | None = None
    recharge_total: Decimal = Decimal("0")
    total_to_pay: Decimal = Decimal("0")
    delivery_address: str
    customer_phone: str | None = None
    notes: str | None
    estimated_delivery_min: int | None
    payment_method: str
    payment_status: str
    payment_id: str | None
    preference_id: str | None
    cep_status: str | None = None
    cep_validated_at: datetime | None = None
    coupon_code: str | None
    discount_amount: Decimal
    platform_commission: Decimal
    flat_usage_fee: Decimal
    delivery_earnings: Decimal
    surcharge_id: UUID | None = None
    surcharge_label: str | None = None
    surcharge_total: Decimal = Decimal("0")
    surcharge_courier: Decimal = Decimal("0")
    surcharge_platform: Decimal = Decimal("0")
    tip_amount: Decimal = Decimal("0")
    scheduled_for: datetime | None = None
    scheduled_outside_hours: bool = False
    scheduled_approval_status: str | None = None
    scheduled_approval_deadline: datetime | None = None
    scheduled_approved_at: datetime | None = None
    scheduled_prep_ack: bool = False
    scheduled_prep_ack_at: datetime | None = None
    scheduled_reminder_sent_at: datetime | None = None
    courier_support_requested: bool = False
    courier_support_fee: Decimal = Decimal("0")
    courier_support_requested_at: datetime | None = None
    courier_support_alert_at: datetime | None = None
    delivery_mode: str = "platform"
    fulfillment_type: str = "delivery"
    restaurant_owes_platform: Decimal = Decimal("0")
    points_redeemed: int = 0
    loyalty_discount: Decimal = Decimal("0")
    referral_credit_amount: Decimal = Decimal("0")
    membership_discount: Decimal = Decimal("0")
    requires_courier_approval: bool = False
    no_courier_hold: bool = False
    no_courier_notified_at: datetime | None = None
    no_courier_decision_deadline: datetime | None = None
    courier_alert_at: datetime | None = None
    near_closing: bool = False
    business_confirmation_deadline: datetime | None = None
    admin_delivery: bool = False
    admin_delivery_by: UUID | None = None
    awaiting_courier_at: datetime | None = None
    courier_approval_deadline: datetime | None = None
    refund_account_holder: str | None = None
    refund_bank: str | None = None
    refund_clabe: str | None = None
    placed_at: datetime
    confirmed_at: datetime | None
    ready_at: datetime | None = None
    picked_up_at: datetime | None
    delivered_at: datetime | None
    cancelled_at: datetime | None = None
    cancelled_by: UUID | None = None
    cancellation_reason: str | None = None
    refund_amount: Decimal = Decimal("0")
    refund_status: str = "none"
    items: list[OrderItemOut] = []

    class Config:
        from_attributes = True


class CancelOrderRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class TransferValidationRequest(BaseModel):
    clave_rastreo: str = Field(..., min_length=4, max_length=30)
    sender_bank: str = Field(..., min_length=5, max_length=5)
    transfer_date: date | None = None


class OrderFail(BaseModel):
    reason_code: str = Field(..., max_length=30)
    notes: str | None = Field(default=None, max_length=500)
    photo_url: str = Field(..., min_length=5, max_length=500)
    lat: float | None = None
    lng: float | None = None


class RefundAccountUpdate(BaseModel):
    refund_account_holder: str = Field(..., min_length=3, max_length=150)
    refund_bank: str = Field(..., min_length=2, max_length=100)
    refund_clabe: str = Field(..., min_length=1, max_length=30)


class CancellationPolicyOut(BaseModel):
    customer_allowed_statuses: list[str]
    restaurant_allowed_statuses: list[str]
    window_min: int
    refund_enabled: bool
    customer_message: str


class AvailableOrderOut(OrderOut):
    restaurant_name: str | None = None
    restaurant_lat: float | None = None
    restaurant_lng: float | None = None
    distance_km: float | None = None
    eta_min: int | None = None


class OrderStatusUpdate(BaseModel):
    status: str = Field(..., pattern=r"^(pending|confirmed|awaiting_courier|preparing|ready|in_delivery|picked_up|delivered|cancelled)$")
    accept_early_prep: bool = False


class ScheduledApprovalRequest(BaseModel):
    accept: bool


class AdminAssignCourierRequest(BaseModel):
    courier_id: UUID


class AdminAssignGroupRequest(BaseModel):
    courier_id: UUID
    order_ids: list[UUID] = Field(..., min_length=1, max_length=5)


class AdminOrderStatusUpdate(BaseModel):
    status: str = Field(..., pattern=r"^(picked_up|delivered)$")


class TrackPoint(BaseModel):
    lat: float
    lng: float


class TrackingStep(BaseModel):
    key: str
    label: str
    completed: bool
    at: datetime | None = None


class TrackingOut(BaseModel):
    order_id: UUID
    status: str
    timeline: list[TrackingStep]
    restaurant: TrackPoint | None
    destination: TrackPoint | None
    courier: TrackPoint | None
    distance_km: float | None
    eta_min: int | None
    estimated_delivery_min: int | None
    courier_updated_at: datetime | None
