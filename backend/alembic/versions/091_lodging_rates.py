"""Tarifas por temporada y precio de fin de semana para alojamiento.

Revision ID: 091
Revises: 090
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "091"
down_revision = "090"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "business_services",
        sa.Column("weekend_price", sa.Numeric(10, 2), nullable=True),
    )
    op.create_table(
        "lodging_rates",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("unit_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("price_per_night", sa.Numeric(10, 2), nullable=False),
        sa.Column("min_nights", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["business_services.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_lodging_rates_unit_id", "lodging_rates", ["unit_id"])
    op.create_index("ix_lodging_rates_start_date", "lodging_rates", ["start_date"])


def downgrade() -> None:
    op.drop_index("ix_lodging_rates_start_date", table_name="lodging_rates")
    op.drop_index("ix_lodging_rates_unit_id", table_name="lodging_rates")
    op.drop_table("lodging_rates")
    op.drop_column("business_services", "weekend_price")
