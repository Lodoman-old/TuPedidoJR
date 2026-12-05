"""Marca reservas de alojamiento ya incluidas en una liquidacion.

Revision ID: 093
Revises: 092
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "093"
down_revision = "092"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "rental_bookings",
        sa.Column(
            "lodging_payout_settled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.alter_column("rental_bookings", "lodging_payout_settled", server_default=None)


def downgrade() -> None:
    op.drop_column("rental_bookings", "lodging_payout_settled")
