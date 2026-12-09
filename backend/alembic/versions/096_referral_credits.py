"""Creditos de referidos y descuento por pedido.

Revision ID: 096
Revises: 095
Create Date: 2026-12-09
"""
import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "096"
down_revision = "095"
branch_labels = None
depends_on = None


SETTINGS = [
    ("REFERRAL_REWARD_MODE", "credit", "credit = credito en pesos; points = puntos"),
    ("REFERRAL_CREDIT_AMOUNT", "10.0", "Credito por referido exitoso"),
    ("REFERRAL_CREDIT_MAX_PER_ORDER", "10.0", "Maximo de credito por pedido"),
    ("REFERRAL_CREDIT_EXPIRES_DAYS", "90", "Dias de vigencia del credito"),
]


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column(
            "referral_credit_amount",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
    )
    op.alter_column("orders", "referral_credit_amount", server_default=None)

    op.create_table(
        "user_credits",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("remaining_amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_order_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["used_order_id"], ["orders.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_user_credits_user_id", "user_credits", ["user_id"])
    op.create_index("ix_user_credits_kind", "user_credits", ["kind"])
    op.create_index("ix_user_credits_status", "user_credits", ["status"])
    op.create_index("ix_user_credits_expires_at", "user_credits", ["expires_at"])
    op.create_index("ix_user_credits_used_order_id", "user_credits", ["used_order_id"])

    now = datetime.now(timezone.utc)
    for key, value, description in SETTINGS:
        op.get_bind().execute(
            sa.text(
                "INSERT INTO settings (id, key, value, description, created_at, updated_at) "
                "VALUES (:id, :key, :value, :description, :now, :now) "
                "ON CONFLICT (key) DO NOTHING"
            ),
            {
                "id": uuid.uuid4(),
                "key": key,
                "value": value,
                "description": description,
                "now": now,
            },
        )


def downgrade() -> None:
    op.drop_index("ix_user_credits_used_order_id", table_name="user_credits")
    op.drop_index("ix_user_credits_expires_at", table_name="user_credits")
    op.drop_index("ix_user_credits_status", table_name="user_credits")
    op.drop_index("ix_user_credits_kind", table_name="user_credits")
    op.drop_index("ix_user_credits_user_id", table_name="user_credits")
    op.drop_table("user_credits")
    op.drop_column("orders", "referral_credit_amount")
    op.execute(
        sa.text(
            "DELETE FROM settings WHERE key IN ("
            "'REFERRAL_REWARD_MODE','REFERRAL_CREDIT_AMOUNT',"
            "'REFERRAL_CREDIT_MAX_PER_ORDER','REFERRAL_CREDIT_EXPIRES_DAYS'"
            ")"
        )
    )
