from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, DECIMAL, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship
from geoalchemy2 import Geography

from app.db.base import Base, TimestampMixin


class Order(TimestampMixin, Base):
    __tablename__ = "orders"

    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    restaurant_id = Column(UUID(as_uuid=True), ForeignKey("restaurants.id"), nullable=False)
    parent_order_id = Column(
        UUID(as_uuid=True),
        ForeignKey("order_groups.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    appointment_id = Column(UUID(as_uuid=True), ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True, index=True)
    delivery_person_id = Column(UUID(as_uuid=True), ForeignKey("delivery_persons.id"), nullable=True)
    status = Column(String(20), default="pending", nullable=False)
    prices_pending = Column(Boolean, default=False, nullable=False)
    subtotal = Column(DECIMAL(10, 2), nullable=False)
    delivery_fee = Column(DECIMAL(10, 2), nullable=False)
    total = Column(DECIMAL(10, 2), nullable=False)
    delivery_address = Column(Text, nullable=False)
    delivery_location = Column(Geography(geometry_type="POINT", srid=4326), nullable=False)
    notes = Column(Text, nullable=True)
    estimated_delivery_min = Column(Integer, nullable=True)

    payment_method = Column(String(10), default="mp", nullable=False)
    payment_status = Column(String(20), default="pending", nullable=False)
    payment_id = Column(String, nullable=True)
    preference_id = Column(String, nullable=True)
    transfer_tracking_key = Column(String(30), nullable=True, unique=True, index=True)
    cep_status = Column(String(20), nullable=True)
    cep_validated_at = Column(DateTime(timezone=True), nullable=True)
    cep_sender_bank = Column(String(80), nullable=True)
    cep_receiver_bank = Column(String(80), nullable=True)
    cep_payload = Column(JSONB, nullable=True)

    coupon_id = Column(UUID(as_uuid=True), ForeignKey("coupons.id"), nullable=True)
    coupon_code = Column(String(50), nullable=True)
    discount_amount = Column(DECIMAL(10, 2), default=0, nullable=False)

    platform_commission = Column(DECIMAL(10, 2), default=0, nullable=False)
    flat_usage_fee = Column(DECIMAL(10, 2), default=0, nullable=False)
    guest_service_fee = Column(DECIMAL(10, 2), default=0, nullable=False)
    delivery_earnings = Column(DECIMAL(10, 2), default=0, nullable=False)
    delivery_distance_km = Column(DECIMAL(8, 2), nullable=True)

    placed_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    ready_at = Column(DateTime(timezone=True), nullable=True)
    picked_up_at = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)

    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    cancellation_reason = Column(Text, nullable=True)
    refund_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    refund_status = Column(String(20), default="none", nullable=False)
    restaurant_paid_with_advance = Column(Boolean, default=False, nullable=False)
    tip_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    scheduled_for = Column(DateTime(timezone=True), nullable=True)
    scheduled_outside_hours = Column(Boolean, default=False, nullable=False)
    scheduled_approval_status = Column(String(20), nullable=True)
    scheduled_approval_deadline = Column(DateTime(timezone=True), nullable=True)
    scheduled_approved_at = Column(DateTime(timezone=True), nullable=True)
    scheduled_prep_ack = Column(Boolean, default=False, nullable=False)
    scheduled_prep_ack_at = Column(DateTime(timezone=True), nullable=True)
    scheduled_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    courier_support_requested = Column(Boolean, default=False, nullable=False)
    courier_support_fee = Column(DECIMAL(10, 2), default=0, nullable=False)
    courier_support_requested_at = Column(DateTime(timezone=True), nullable=True)
    courier_support_alert_at = Column(DateTime(timezone=True), nullable=True)
    delivery_mode = Column(String(20), default="platform", nullable=False)
    fulfillment_type = Column(String(10), default="delivery", nullable=False)
    restaurant_owes_platform = Column(DECIMAL(10, 2), default=0, nullable=False)
    restaurant_charge_settled = Column(Boolean, default=False, nullable=False)
    arrival_notified = Column(Boolean, default=False, nullable=False)
    points_redeemed = Column(Integer, default=0, nullable=False)
    loyalty_discount = Column(DECIMAL(10, 2), default=0, nullable=False)
    referral_credit_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    membership_id = Column(
        UUID(as_uuid=True),
        ForeignKey("user_memberships.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    membership_discount = Column(DECIMAL(10, 2), default=0, nullable=False)
    points_awarded = Column(Boolean, default=False, nullable=False)
    requires_courier_approval = Column(Boolean, default=False, nullable=False)
    no_courier_hold = Column(Boolean, default=False, nullable=False)
    no_courier_notified_at = Column(DateTime(timezone=True), nullable=True)
    no_courier_decision_deadline = Column(DateTime(timezone=True), nullable=True)
    courier_alert_at = Column(DateTime(timezone=True), nullable=True)
    near_closing = Column(Boolean, default=False, nullable=False)
    business_confirmation_deadline = Column(DateTime(timezone=True), nullable=True)
    admin_delivery = Column(Boolean, default=False, nullable=False)
    admin_delivery_by = Column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    courier_credit_applied = Column(Boolean, default=False, nullable=False)
    debt_charged = Column(DECIMAL(10, 2), default=0, nullable=False)
    redelivery_fee = Column(DECIMAL(10, 2), default=0, nullable=False)
    incident_id = Column(UUID(as_uuid=True), nullable=True)
    awaiting_courier_at = Column(DateTime(timezone=True), nullable=True)
    courier_approval_deadline = Column(DateTime(timezone=True), nullable=True)
    refund_account_holder = Column(String(150), nullable=True)
    refund_bank = Column(String(100), nullable=True)
    refund_clabe = Column(String(18), nullable=True)

    recharge_company = Column(String(40), nullable=True)
    recharge_phone = Column(String(20), nullable=True)
    recharge_product_code = Column(String(30), nullable=True)
    recharge_product_description = Column(String(200), nullable=True)
    recharge_kind = Column(String(20), nullable=True)
    recharge_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    recharge_fee = Column(DECIMAL(10, 2), default=0, nullable=False)
    recharge_status = Column(String(20), nullable=True)

    surcharge_id = Column(
        UUID(as_uuid=True),
        ForeignKey("delivery_surcharges.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    surcharge_label = Column(String(80), nullable=True)
    surcharge_total = Column(DECIMAL(10, 2), default=0, nullable=False)
    surcharge_courier = Column(DECIMAL(10, 2), default=0, nullable=False)
    surcharge_platform = Column(DECIMAL(10, 2), default=0, nullable=False)

    review_requested_at = Column(DateTime(timezone=True), nullable=True)
    review_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    review_points_awarded = Column(Boolean, default=False, nullable=False)
    delay_alert_at = Column(DateTime(timezone=True), nullable=True)

    @property
    def recharge_total(self):
        return (self.recharge_amount or 0) + (self.recharge_fee or 0)

    @property
    def total_to_pay(self):
        return (self.total or 0) + self.recharge_total

    items = relationship("OrderItem", backref="order", lazy="selectin")
    parent_group = relationship(
        "OrderGroup",
        back_populates="orders",
        foreign_keys=[parent_order_id],
    )
