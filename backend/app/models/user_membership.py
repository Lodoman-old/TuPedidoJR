from sqlalchemy import Column, Date, DateTime, DECIMAL, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.db.base import Base, TimestampMixin


class UserMembership(TimestampMixin, Base):
    """Membresía contratada por un cliente."""

    __tablename__ = "user_memberships"

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    plan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("membership_plans.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    status = Column(String(20), default="pending_payment", nullable=False, index=True)
    starts_at = Column(DateTime(timezone=True), nullable=True)
    ends_at = Column(DateTime(timezone=True), nullable=True)
    deliveries_used = Column(Integer, default=0, nullable=False)
    last_delivery_date = Column(Date, nullable=True)
    price_paid = Column(DECIMAL(10, 2), default=0, nullable=False)
    payment_method = Column(String(20), default="transfer", nullable=False)
    proof_url = Column(Text, nullable=True)
    receipt_status = Column(String(20), default="pending", nullable=False)
    notes = Column(Text, nullable=True)
    renewal_of_id = Column(
        UUID(as_uuid=True),
        ForeignKey("user_memberships.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    renewal_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)

    plan = relationship("MembershipPlan", lazy="selectin")


class MembershipDeliveryUse(TimestampMixin, Base):
    __tablename__ = "membership_delivery_uses"

    membership_id = Column(
        UUID(as_uuid=True),
        ForeignKey("user_memberships.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    order_id = Column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    used_on = Column(Date, nullable=False)
