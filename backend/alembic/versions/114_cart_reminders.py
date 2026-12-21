"""Recordatorios y consentimiento de carrito abandonado.

Revision ID: 114
Revises: 113
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op

revision = "114"
down_revision = "113"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "anonymous_carts",
        sa.Column("reminder_channel", sa.String(20), nullable=True),
    )
    op.add_column(
        "anonymous_carts",
        sa.Column(
            "whatsapp_opt_in",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index(
        "ix_anonymous_carts_updated_at", "anonymous_carts", ["updated_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_anonymous_carts_updated_at", table_name="anonymous_carts")
    op.drop_column("anonymous_carts", "whatsapp_opt_in")
    op.drop_column("anonymous_carts", "reminder_channel")
