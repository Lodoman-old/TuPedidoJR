from sqlalchemy import Column, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class MenuItemStockMovement(TimestampMixin, Base):
    """Movimiento de inventario de un producto."""

    __tablename__ = "menu_item_stock_movements"

    menu_item_id = Column(
        UUID(as_uuid=True),
        ForeignKey("menu_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    order_id = Column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    delta = Column(Integer, nullable=False)
    reason = Column(String(30), nullable=False, index=True)
    note = Column(Text, nullable=True)
