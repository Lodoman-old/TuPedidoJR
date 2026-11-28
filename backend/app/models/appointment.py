from sqlalchemy import Column, DateTime, Float, ForeignKey, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class Appointment(TimestampMixin, Base):
    """Cita de un servicio (barbería, salón, consultorio)."""

    __tablename__ = "appointments"

    restaurant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    service_id = Column(
        UUID(as_uuid=True),
        ForeignKey("business_services.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    staff_id = Column(
        UUID(as_uuid=True),
        ForeignKey("business_staff.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    client_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    client_name = Column(String(120), nullable=False)
    client_phone = Column(String(25), nullable=True)
    service_address = Column(Text, nullable=True)
    service_lat = Column(Float, nullable=True)
    service_lng = Column(Float, nullable=True)
    start_at = Column(DateTime(timezone=True), nullable=False, index=True)
    end_at = Column(DateTime(timezone=True), nullable=False)
    status = Column(String(20), default="confirmed", nullable=False, index=True)
    price = Column(Numeric(10, 2), default=0, nullable=False)
    payment_mode = Column(String(20), default="cash", nullable=False)
    payment_status = Column(String(20), default="cash_pending", nullable=False)
    deposit_amount = Column(Numeric(10, 2), default=0, nullable=False)
    deposit_percent = Column(Numeric(5, 2), default=0, nullable=False)
    online_amount = Column(Numeric(10, 2), default=0, nullable=False)
    cash_due = Column(Numeric(10, 2), default=0, nullable=False)
    business_credit = Column(Numeric(10, 2), default=0, nullable=False)
    business_debt = Column(Numeric(10, 2), default=0, nullable=False)
    platform_fee = Column(Numeric(10, 2), default=0, nullable=False)
    guest_service_fee = Column(Numeric(10, 2), default=0, nullable=False)
    business_fee = Column(Numeric(10, 2), default=0, nullable=False)
    payment_reference = Column(String(120), nullable=True)
    receipt_status = Column(String(20), default="none", nullable=False)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    refund_amount = Column(Numeric(10, 2), default=0, nullable=False)
    client_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    business_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    reassign_status = Column(String(20), default="none", nullable=False)
    reassign_requested_at = Column(DateTime(timezone=True), nullable=True)
    proof_url = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)
