from sqlalchemy import Boolean, Column, DECIMAL, Integer, String, Text

from app.db.base import Base, TimestampMixin


class MembershipPlan(TimestampMixin, Base):
    """Plan de membresía de envíos."""

    __tablename__ = "membership_plans"

    name = Column(String(80), unique=True, nullable=False)
    description = Column(Text, nullable=True)
    price = Column(DECIMAL(10, 2), nullable=False)
    period_days = Column(Integer, default=30, nullable=False)
    free_deliveries = Column(Integer, default=0, nullable=False)
    max_per_day = Column(Integer, default=1, nullable=False)
    max_delivery_fee = Column(DECIMAL(10, 2), default=25, nullable=False)
    discount_percent = Column(DECIMAL(5, 2), default=0, nullable=False)
    max_discount_per_period = Column(DECIMAL(10, 2), default=0, nullable=False)
    min_order_amount = Column(DECIMAL(10, 2), default=0, nullable=False)
    max_distance_km = Column(DECIMAL(5, 2), default=6, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    sort_order = Column(Integer, default=0, nullable=False)
