"""Horario de renta configurable por articulo.

Revision ID: 088
Revises: 087
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "088"
down_revision = "087"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "business_services",
        sa.Column(
            "rental_start_time",
            sa.Time(),
            nullable=False,
            server_default=sa.text("'08:00'"),
        ),
    )
    op.add_column(
        "business_services",
        sa.Column(
            "rental_end_time",
            sa.Time(),
            nullable=False,
            server_default=sa.text("'22:00'"),
        ),
    )
    op.alter_column("business_services", "rental_start_time", server_default=None)
    op.alter_column("business_services", "rental_end_time", server_default=None)


def downgrade() -> None:
    op.drop_column("business_services", "rental_end_time")
    op.drop_column("business_services", "rental_start_time")
