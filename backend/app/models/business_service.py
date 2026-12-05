from datetime import time
from sqlalchemy import Boolean, Column, ForeignKey, Integer, Numeric, String, Text, Time
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class BusinessService(TimestampMixin, Base):
    __tablename__ = "business_services"

    restaurant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(120), nullable=False)
    description = Column(Text, nullable=True)
    duration_min = Column(Integer, default=30, nullable=False)
    price = Column(Numeric(10, 2), default=0, nullable=False)
    stock = Column(Integer, default=1, nullable=False)
    rental_start_time = Column(Time, default=time(8, 0), nullable=False)
    rental_end_time = Column(Time, default=time(22, 0), nullable=False)
    requires_address = Column(Boolean, default=False, nullable=False)
    is_rental = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    sort_order = Column(Integer, default=0, nullable=False)

    # Datos de alojamiento (hoteles, casas, cabañas y departamentos).
    capacity_adults = Column(Integer, default=2, nullable=False)
    capacity_children = Column(Integer, default=0, nullable=False)
    bedrooms = Column(Integer, default=1, nullable=False)
    bathrooms = Column(Integer, default=1, nullable=False)
    beds = Column(Integer, default=1, nullable=False)
    amenities = Column(Text, nullable=True)
    min_nights = Column(Integer, default=1, nullable=False)
    check_in_time = Column(Time, default=time(15, 0), nullable=False)
    check_out_time = Column(Time, default=time(12, 0), nullable=False)
    cleaning_fee = Column(Numeric(10, 2), default=0, nullable=False)
    security_deposit = Column(Numeric(10, 2), default=0, nullable=False)
    weekend_price = Column(Numeric(10, 2), nullable=True)
    image_url = Column(Text, nullable=True)
