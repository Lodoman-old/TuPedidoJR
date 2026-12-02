"""Bloqueos manuales de fechas en rentas.

Revision ID: 087
Revises: 086
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "087"
down_revision = "086"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "rental_bookings",
        sa.Column("is_block", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.alter_column("rental_bookings", "is_block", server_default=None)


def downgrade() -> None:
    op.drop_column("rental_bookings", "is_block")
