from sqlalchemy import Boolean, Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base, TimestampMixin


class AnonymousCart(TimestampMixin, Base):
    """Carrito persistente por dispositivo, incluso sin sesión iniciada."""

    __tablename__ = "anonymous_carts"

    token = Column(String(64), unique=True, nullable=False, index=True)
    payload = Column(JSONB, nullable=False, default=list)
    restaurant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="SET NULL"),
        nullable=True,
    )
    phone = Column(String(20), nullable=True)
    phone_verified = Column(Boolean, default=False, nullable=False)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    reminder_channel = Column(String(20), nullable=True)
    whatsapp_opt_in = Column(Boolean, default=False, nullable=False)
