"""Extras opcionales para reservas de alojamiento.

Revision ID: 092
Revises: 091
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "092"
down_revision = "091"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lodging_extras",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restaurant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("unit_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("price", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("charge_type", sa.String(20), nullable=False, server_default="stay"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["restaurant_id"], ["restaurants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["unit_id"], ["business_services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_lodging_extras_restaurant_id", "lodging_extras", ["restaurant_id"])
    op.create_index("ix_lodging_extras_unit_id", "lodging_extras", ["unit_id"])

    op.create_table(
        "rental_booking_extras",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("booking_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("extra_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("price", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("charge_type", sa.String(20), nullable=False, server_default="stay"),
        sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("subtotal", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["booking_id"], ["rental_bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["extra_id"], ["lodging_extras.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_rental_booking_extras_booking_id", "rental_booking_extras", ["booking_id"]
    )
    op.create_index(
        "ix_rental_booking_extras_extra_id", "rental_booking_extras", ["extra_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_rental_booking_extras_extra_id", table_name="rental_booking_extras")
    op.drop_index("ix_rental_booking_extras_booking_id", table_name="rental_booking_extras")
    op.drop_table("rental_booking_extras")
    op.drop_index("ix_lodging_extras_unit_id", table_name="lodging_extras")
    op.drop_index("ix_lodging_extras_restaurant_id", table_name="lodging_extras")
    op.drop_table("lodging_extras")
