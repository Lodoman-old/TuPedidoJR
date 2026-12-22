from sqlalchemy import Boolean, Column, DateTime, DECIMAL, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.db.base import Base, TimestampMixin


class MenuItem(TimestampMixin, Base):
    __tablename__ = "menu_items"
    __table_args__ = (
        UniqueConstraint(
            "restaurant_id",
            "external_sku",
            name="uq_menu_items_restaurant_external_sku",
        ),
    )

    restaurant_id = Column(UUID(as_uuid=True), ForeignKey("restaurants.id"), nullable=False)
    category_id = Column(UUID(as_uuid=True), ForeignKey("menu_categories.id"), nullable=True)
    name = Column(String(150), nullable=False)
    description = Column(Text, nullable=True)
    price = Column(DECIMAL(10, 2), nullable=False)
    price_on_request = Column(Boolean, default=False, nullable=False)
    open_price = Column(Boolean, default=False, nullable=False)
    price_note = Column(String(100), nullable=True)
    image_url = Column(Text, nullable=True)
    is_available = Column(Boolean, default=True, nullable=False)
    is_upsell = Column(Boolean, default=False, nullable=False)
    preparation_time_min = Column(Integer, nullable=True)
    external_sku = Column(String(100), nullable=True, index=True)
    availability_status = Column(String(20), default="in_stock", nullable=False)
    lead_time_days = Column(Integer, default=0, nullable=False)
    stock_quantity = Column(Integer, nullable=True)
    low_stock_threshold = Column(Integer, default=0, nullable=False)
    low_stock_alerted_at = Column(DateTime(timezone=True), nullable=True)

    option_groups = relationship(
        "MenuOptionGroup",
        back_populates="menu_item",
        lazy="selectin",
        cascade="all, delete-orphan",
        order_by="MenuOptionGroup.sort_order",
    )
