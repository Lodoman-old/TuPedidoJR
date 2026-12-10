"""Estado de entrega, reportes y silencios del chat.

Revision ID: 107
Revises: 106
Create Date: 2026-12-10
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "107"
down_revision = "106"
branch_labels = None
depends_on = None

TABLES = (
    "order_chat_messages",
    "booking_chat_messages",
    "service_chat_messages",
)


def upgrade() -> None:
    for table in TABLES:
        op.add_column(
            table,
            sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            f"ix_{table}_delivered_at",
            table,
            ["delivered_at"],
        )

    op.create_table(
        "chat_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("message_kind", sa.String(length=30), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "reporter_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "message_kind",
            "message_id",
            "reporter_user_id",
            name="uq_chat_reports_message_reporter",
        ),
    )
    op.create_index(
        "ix_chat_reports_message_kind", "chat_reports", ["message_kind"]
    )
    op.create_index("ix_chat_reports_message_id", "chat_reports", ["message_id"])
    op.create_index(
        "ix_chat_reports_reporter_user_id", "chat_reports", ["reporter_user_id"]
    )

    op.create_table(
        "chat_mutes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope", sa.String(length=120), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("user_id", "scope", name="uq_chat_mutes_user_scope"),
    )
    op.create_index("ix_chat_mutes_user_id", "chat_mutes", ["user_id"])
    op.create_index("ix_chat_mutes_scope", "chat_mutes", ["scope"])


def downgrade() -> None:
    op.drop_index("ix_chat_mutes_scope", table_name="chat_mutes")
    op.drop_index("ix_chat_mutes_user_id", table_name="chat_mutes")
    op.drop_table("chat_mutes")

    op.drop_index("ix_chat_reports_reporter_user_id", table_name="chat_reports")
    op.drop_index("ix_chat_reports_message_id", table_name="chat_reports")
    op.drop_index("ix_chat_reports_message_kind", table_name="chat_reports")
    op.drop_table("chat_reports")

    for table in TABLES:
        op.drop_index(f"ix_{table}_delivered_at", table_name=table)
        op.drop_column(table, "delivered_at")
