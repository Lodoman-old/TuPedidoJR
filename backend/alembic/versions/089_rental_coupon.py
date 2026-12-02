"""Cupones aplicados a reservas de renta.

Revision ID: 089
Revises: 088
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "089"
down_revision = "088"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "rental_bookings",
        sa.Column("coupon_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_rental_bookings_coupon",
        "rental_bookings",
        "coupons",
        ["coupon_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "rental_bookings",
        sa.Column("coupon_code", sa.String(50), nullable=True),
    )
    op.add_column(
        "rental_bookings",
        sa.Column(
            "discount_amount",
            sa.Numeric(10, 2),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.alter_column("rental_bookings", "discount_amount", server_default=None)


def downgrade() -> None:
    op.drop_constraint("fk_rental_bookings_coupon", "rental_bookings", type_="foreignkey")
    op.drop_column("rental_bookings", "discount_amount")
    op.drop_column("rental_bookings", "coupon_code")
    op.drop_column("rental_bookings", "coupon_id")
