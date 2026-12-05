from sqlalchemy import Column, Date, ForeignKey, Integer, Numeric, String
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class LodgingRate(TimestampMixin, Base):
    """Tarifa especial por rango de fechas para una unidad de alojamiento."""

    __tablename__ = "lodging_rates"

    unit_id = Column(
        UUID(as_uuid=True),
        ForeignKey("business_services.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(120), nullable=False)
    start_date = Column(Date, nullable=False, index=True)
    end_date = Column(Date, nullable=False)
    price_per_night = Column(Numeric(10, 2), nullable=False)
    min_nights = Column(Integer, nullable=True)
