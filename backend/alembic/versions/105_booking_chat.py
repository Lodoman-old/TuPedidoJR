"""Chat interno para citas, rentas y alojamiento.

Revision ID: 105
Revises: 104
Create Date: 2026-12-10
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "105"
down_revision = "104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_chat_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("context_type", sa.String(length=20), nullable=False),
        sa.Column("context_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "restaurant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("restaurants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "client_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "sender_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("sender_role", sa.String(length=20), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("attachment_url", sa.String(length=500), nullable=True),
        sa.Column("attachment_type", sa.String(length=20), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "deleted_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
    )
    op.create_index(
        "ix_booking_chat_messages_context_type",
        "booking_chat_messages",
        ["context_type"],
    )
    op.create_index(
        "ix_booking_chat_messages_context_id",
        "booking_chat_messages",
        ["context_id"],
    )
    op.create_index(
        "ix_booking_chat_messages_restaurant_id",
        "booking_chat_messages",
        ["restaurant_id"],
    )
    op.create_index(
        "ix_booking_chat_messages_client_user_id",
        "booking_chat_messages",
        ["client_user_id"],
    )
    op.create_index(
        "ix_booking_chat_messages_sender_user_id",
        "booking_chat_messages",
        ["sender_user_id"],
    )
    op.create_index(
        "ix_booking_chat_messages_read_at",
        "booking_chat_messages",
        ["read_at"],
    )
    op.create_index(
        "ix_booking_chat_messages_deleted_at",
        "booking_chat_messages",
        ["deleted_at"],
    )
    op.create_index(
        "ix_booking_chat_context_created",
        "booking_chat_messages",
        ["context_type", "context_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_booking_chat_context_created", table_name="booking_chat_messages"
    )
    op.drop_index(
        "ix_booking_chat_messages_deleted_at", table_name="booking_chat_messages"
    )
    op.drop_index(
        "ix_booking_chat_messages_read_at", table_name="booking_chat_messages"
    )
    op.drop_index(
        "ix_booking_chat_messages_sender_user_id", table_name="booking_chat_messages"
    )
    op.drop_index(
        "ix_booking_chat_messages_client_user_id", table_name="booking_chat_messages"
    )
    op.drop_index(
        "ix_booking_chat_messages_restaurant_id", table_name="booking_chat_messages"
    )
    op.drop_index(
        "ix_booking_chat_messages_context_id", table_name="booking_chat_messages"
    )
    op.drop_index(
        "ix_booking_chat_messages_context_type", table_name="booking_chat_messages"
    )
    op.drop_table("booking_chat_messages")
