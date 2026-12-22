"""Pausa temporal de ventas para negocios.

Revision ID: 119
Revises: 118
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "119"
down_revision = "118"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "restaurants",
        sa.Column("sales_paused_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "restaurants",
        sa.Column(
            "sales_paused_until", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "restaurants",
        sa.Column("sales_pause_reason", sa.String(length=120), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("restaurants", "sales_pause_reason")
    op.drop_column("restaurants", "sales_paused_until")
    op.drop_column("restaurants", "sales_paused_at")
