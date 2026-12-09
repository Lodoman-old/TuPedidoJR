"""Reglas de cupones de plataforma y registro de canjes.

Revision ID: 098
Revises: 097
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "098"
down_revision = "097"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "coupons",
        sa.Column(
            "first_order_only",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "coupons",
        sa.Column(
            "max_uses_per_user",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.alter_column("coupons", "first_order_only", server_default=None)
    op.alter_column("coupons", "max_uses_per_user", server_default=None)

    op.create_table(
        "coupon_redemptions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("coupon_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["coupon_id"], ["coupons.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "coupon_id",
            "order_id",
            name="uq_coupon_redemptions_order",
        ),
    )
    op.create_index(
        "ix_coupon_redemptions_coupon_id", "coupon_redemptions", ["coupon_id"]
    )
    op.create_index(
        "ix_coupon_redemptions_user_id", "coupon_redemptions", ["user_id"]
    )
    op.create_index(
        "ix_coupon_redemptions_order_id", "coupon_redemptions", ["order_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_coupon_redemptions_order_id", table_name="coupon_redemptions")
    op.drop_index("ix_coupon_redemptions_user_id", table_name="coupon_redemptions")
    op.drop_index("ix_coupon_redemptions_coupon_id", table_name="coupon_redemptions")
    op.drop_table("coupon_redemptions")
    op.drop_column("coupons", "max_uses_per_user")
    op.drop_column("coupons", "first_order_only")
