from sqlalchemy import Boolean, Column, DateTime, DECIMAL, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class DeliverySurcharge(TimestampMixin, Base):
    """Recargo temporal de reparto (clima adverso, operativo, etc.).

    Los montos se capturan y reparten en pesos enteros: una parte para el
    repartidor y el resto para la plataforma.
    """

    __tablename__ = "delivery_surcharges"

    reason = Column(String(30), nullable=False, default="other")
    label = Column(String(80), nullable=False)
    amount = Column(DECIMAL(10, 2), nullable=False, default=0)
    courier_amount = Column(DECIMAL(10, 2), nullable=False, default=0)
    platform_amount = Column(DECIMAL(10, 2), nullable=False, default=0)
    starts_at = Column(DateTime(timezone=True), nullable=False)
    ends_at = Column(DateTime(timezone=True), nullable=True)
    active = Column(Boolean, nullable=False, default=True, index=True)
    notes = Column(Text, nullable=True)
    created_by = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    deactivated_at = Column(DateTime(timezone=True), nullable=True)
    deactivated_by = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
