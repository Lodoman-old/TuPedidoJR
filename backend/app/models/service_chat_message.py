from sqlalchemy import Column, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class ServiceChatMessage(TimestampMixin, Base):
    """Chat para envíos, mandados, reservaciones y solicitudes de producto."""

    __tablename__ = "service_chat_messages"
    __table_args__ = (
        Index(
            "ix_service_chat_context_created",
            "context_type",
            "context_id",
            "created_at",
        ),
        Index("ix_service_chat_messages_read_at", "read_at"),
        Index("ix_service_chat_messages_deleted_at", "deleted_at"),
    )

    context_type = Column(String(30), nullable=False, index=True)
    context_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    restaurant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    client_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    courier_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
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
