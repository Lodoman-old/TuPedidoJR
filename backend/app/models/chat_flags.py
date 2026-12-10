from sqlalchemy import Column, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base, TimestampMixin


class ChatReport(TimestampMixin, Base):
    """Reporte de un mensaje de chat para revisión del administrador."""

    __tablename__ = "chat_reports"
    __table_args__ = (
        UniqueConstraint(
            "message_kind",
            "message_id",
            "reporter_user_id",
            name="uq_chat_reports_message_reporter",
        ),
        Index("ix_chat_reports_message_kind", "message_kind"),
        Index("ix_chat_reports_message_id", "message_id"),
        Index("ix_chat_reports_reporter_user_id", "reporter_user_id"),
    )

    message_kind = Column(String(30), nullable=False)
    message_id = Column(UUID(as_uuid=True), nullable=False)
    reporter_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reason = Column(String(300), nullable=True)


class ChatMute(TimestampMixin, Base):
    """Conversación silenciada por un usuario (solo detiene las notificaciones)."""

    __tablename__ = "chat_mutes"
    __table_args__ = (
        UniqueConstraint("user_id", "scope", name="uq_chat_mutes_user_scope"),
        Index("ix_chat_mutes_user_id", "user_id"),
        Index("ix_chat_mutes_scope", "scope"),
    )

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    scope = Column(String(120), nullable=False)
