"""Chat interno por pedido entre cliente, negocio y repartidor.

Revision ID: 103
Revises: 102
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "103"
down_revision = "102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_chat_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "order_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel", sa.String(length=20), nullable=False),
        sa.Column(
            "sender_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("sender_role", sa.String(length=20), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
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
        "ix_order_chat_messages_order_id", "order_chat_messages", ["order_id"]
    )
    op.create_index(
        "ix_order_chat_messages_channel", "order_chat_messages", ["channel"]
    )
    op.create_index(
        "ix_order_chat_messages_sender_user_id",
        "order_chat_messages",
        ["sender_user_id"],
    )
    op.create_index(
        "ix_order_chat_messages_read_at", "order_chat_messages", ["read_at"]
    )
    op.create_index(
        "ix_order_chat_messages_order_channel_created",
        "order_chat_messages",
        ["order_id", "channel", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_order_chat_messages_order_channel_created",
        table_name="order_chat_messages",
    )
    op.drop_index("ix_order_chat_messages_read_at", table_name="order_chat_messages")
    op.drop_index(
        "ix_order_chat_messages_sender_user_id", table_name="order_chat_messages"
    )
    op.drop_index("ix_order_chat_messages_channel", table_name="order_chat_messages")
    op.drop_index("ix_order_chat_messages_order_id", table_name="order_chat_messages")
    op.drop_table("order_chat_messages")
