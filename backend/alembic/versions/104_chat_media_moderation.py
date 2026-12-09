"""Fotos, no leidos y moderacion del chat interno.

Revision ID: 104
Revises: 103
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "104"
down_revision = "103"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "order_chat_messages",
        sa.Column("attachment_url", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "order_chat_messages",
        sa.Column("attachment_type", sa.String(length=20), nullable=True),
    )
    op.add_column(
        "order_chat_messages",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "order_chat_messages",
        sa.Column(
            "deleted_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_order_chat_messages_deleted_at",
        "order_chat_messages",
        ["deleted_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_order_chat_messages_deleted_at", table_name="order_chat_messages")
    op.drop_column("order_chat_messages", "deleted_by")
    op.drop_column("order_chat_messages", "deleted_at")
    op.drop_column("order_chat_messages", "attachment_type")
    op.drop_column("order_chat_messages", "attachment_url")
