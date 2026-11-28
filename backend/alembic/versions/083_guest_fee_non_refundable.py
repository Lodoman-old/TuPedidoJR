"""Cargo de invitado no reembolsable en citas, rentas y reservaciones.

Revision ID: 083
Revises: 082
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = "083"
down_revision = "082"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("reservations", "appointments", "rental_bookings"):
        op.add_column(
            table,
            sa.Column(
                "guest_service_fee",
                sa.Numeric(10, 2),
                nullable=False,
                server_default=sa.text("0"),
            ),
        )


def downgrade() -> None:
    for table in ("rental_bookings", "appointments", "reservations"):
        op.drop_column(table, "guest_service_fee")
