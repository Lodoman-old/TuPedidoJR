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
