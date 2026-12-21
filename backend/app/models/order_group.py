from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, DECIMAL, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship
from geoalchemy2 import Geography

from app.db.base import Base, TimestampMixin


class OrderGroup(TimestampMixin, Base):
    """Pedido padre que agrupa varios subpedidos de distintos negocios."""

    __tablename__ = "order_groups"

    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    status = Column(String(20), default="pending", nullable=False, index=True)
    delivery_address = Column(Text, nullable=False)
    delivery_location = Column(
        Geography(geometry_type="POINT", srid=4326), nullable=False
    )
    notes = Column(Text, nullable=True)

    subtotal = Column(DECIMAL(10, 2), default=0, nullable=False)
    delivery_total = Column(DECIMAL(10, 2), default=0, nullable=False)
    service_fee = Column(DECIMAL(10, 2), default=0, nullable=False)
    guest_service_fee = Column(DECIMAL(10, 2), default=0, nullable=False)
    tip_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    loyalty_discount = Column(DECIMAL(10, 2), default=0, nullable=False)
    referral_credit_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    membership_id = Column(
        UUID(as_uuid=True),
        ForeignKey("user_memberships.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    membership_discount = Column(DECIMAL(10, 2), default=0, nullable=False)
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
    total = Column(DECIMAL(10, 2), default=0, nullable=False)

    payment_method = Column(String(10), default="transfer", nullable=False)
    payment_status = Column(String(20), default="pending", nullable=False)
    transfer_tracking_key = Column(
        String(30), nullable=True, unique=True, index=True
    )
    cep_status = Column(String(20), nullable=True)
    cep_validated_at = Column(DateTime(timezone=True), nullable=True)
    cep_sender_bank = Column(String(80), nullable=True)
    cep_receiver_bank = Column(String(80), nullable=True)
    cep_payload = Column(JSONB, nullable=True)

    placed_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    scheduled_for = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    cancellation_reason = Column(Text, nullable=True)
    refund_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    refund_status = Column(String(20), default="none", nullable=False)

    orders = relationship(
        "Order",
        back_populates="parent_group",
        lazy="selectin",
        foreign_keys="Order.parent_order_id",
    )

    @property
    def total_to_pay(self):
        return self.total or 0
