from sqlalchemy import Column, DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class UserCredit(TimestampMixin, Base):
    """Crédito a favor del usuario (referidos, promociones o ajustes)."""

    __tablename__ = "user_credits"

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    amount = Column(Numeric(10, 2), nullable=False)
    remaining_amount = Column(Numeric(10, 2), nullable=False)
    kind = Column(String(30), default="referral", nullable=False, index=True)
    status = Column(String(20), default="active", nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    used_order_id = Column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    notes = Column(Text, nullable=True)
