from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class PhoneVerification(TimestampMixin, Base):
    """Código temporal para verificar un teléfono por WhatsApp."""

    __tablename__ = "phone_verifications"

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    phone = Column(String(20), nullable=False, index=True)
    code_hash = Column(String(128), nullable=False)
    code_plain = Column(String(10), nullable=True)
    purpose = Column(String(30), default="guest_checkout", nullable=False)
    provider = Column(String(20), default="manual", nullable=False)
    provider_message_id = Column(String(100), nullable=True)
    status = Column(String(20), default="pending", nullable=False, index=True)
    attempts = Column(Integer, default=0, nullable=False)
    max_attempts = Column(Integer, default=5, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(300), nullable=True)
    ip = Column(String(64), nullable=True)
