from sqlalchemy import Column, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base, TimestampMixin


class AnalyticsEvent(TimestampMixin, Base):
    """Evento de navegación usado para el embudo de analítica.

    Los eventos son deliberadamente ligeros: no guardan direcciones, teléfonos
    ni contenido de pedidos. Solo el negocio, el tipo de evento y datos
    agregables como el producto que se agregó al carrito.
    """

    __tablename__ = "analytics_events"
    __table_args__ = (
        Index("ix_analytics_events_created_at", "created_at"),
        Index("ix_analytics_events_type_created", "event_type", "created_at"),
    )

    restaurant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    visitor_id = Column(String(64), nullable=True, index=True)
    event_type = Column(String(32), nullable=False, index=True)
    path = Column(String(300), nullable=True)
    event_data = Column(JSONB, default=dict, nullable=False)
