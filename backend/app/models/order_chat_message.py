from sqlalchemy import Column, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class OrderChatMessage(TimestampMixin, Base):
    """Mensaje del chat interno de un pedido.

    ``channel`` separa la conversación con el negocio de la conversación con
    el repartidor. Nunca guarda ni expone teléfonos: solo el texto del mensaje,
    una foto opcional y quién lo envió dentro de la plataforma.
    """

    __tablename__ = "order_chat_messages"
    __table_args__ = (
        Index(
            "ix_order_chat_messages_order_channel_created",
            "order_id",
            "channel",
            "created_at",
        ),
        Index("ix_order_chat_messages_read_at", "read_at"),
        Index("ix_order_chat_messages_deleted_at", "deleted_at"),
    )

    order_id = Column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel = Column(String(20), nullable=False, index=True)
    sender_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sender_role = Column(String(20), nullable=False)
    body = Column(Text, nullable=False, default="")
    attachment_url = Column(String(500), nullable=True)
    attachment_type = Column(String(20), nullable=True)
    read_at = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deleted_by = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

