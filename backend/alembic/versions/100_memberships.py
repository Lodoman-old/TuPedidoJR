"""Membresias de envio y pagos validados por apiCEP.

Revision ID: 100
Revises: 099
Create Date: 2026-12-09
"""
import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "100"
down_revision = "099"
branch_labels = None
depends_on = None


PLANS = [
    ("Envío Básico", "2 envíos gratis al mes", "49.0", 2, "0"),
    ("Envío Plus", "4 envíos gratis al mes + 5% de descuento", "99.0", 4, "5"),
    ("Envío Pro", "6 envíos gratis al mes + 5% de descuento", "149.0", 6, "5"),
]


def upgrade() -> None:
    op.create_table(
        "membership_plans",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("price", sa.Numeric(10, 2), nullable=False),
        sa.Column("period_days", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("free_deliveries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_per_day", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("max_delivery_fee", sa.Numeric(10, 2), nullable=False, server_default="25"),
        sa.Column("discount_percent", sa.Numeric(5, 2), nullable=False, server_default="0"),
        sa.Column("min_order_amount", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("max_distance_km", sa.Numeric(5, 2), nullable=False, server_default="6"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )

    op.create_table(
        "user_memberships",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending_payment"),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deliveries_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_delivery_date", sa.Date(), nullable=True),
        sa.Column("price_paid", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("payment_method", sa.String(20), nullable=False, server_default="transfer"),
        sa.Column("proof_url", sa.Text(), nullable=True),
        sa.Column("receipt_status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["plan_id"], ["membership_plans.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_user_memberships_user_id", "user_memberships", ["user_id"])
    op.create_index("ix_user_memberships_plan_id", "user_memberships", ["plan_id"])
    op.create_index("ix_user_memberships_status", "user_memberships", ["status"])

    op.create_table(
        "membership_delivery_uses",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("membership_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("used_on", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["membership_id"], ["user_memberships.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_id"),
    )
    op.create_index(
        "ix_membership_delivery_uses_membership_id",
        "membership_delivery_uses",
        ["membership_id"],
    )
    op.create_index(
        "ix_membership_delivery_uses_order_id",
        "membership_delivery_uses",
        ["order_id"],
    )

    op.add_column(
        "orders", sa.Column("membership_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "orders",
        sa.Column(
            "membership_discount",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
    )
    op.create_index("ix_orders_membership_id", "orders", ["membership_id"])
    op.create_foreign_key(
        "fk_orders_membership_id",
        "orders",
        "user_memberships",
        ["membership_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.alter_column("orders", "membership_discount", server_default=None)

    bind = op.get_bind()
    now = datetime.now(timezone.utc)
    for name, description, price, free, discount in PLANS:
        bind.execute(
            sa.text(
                "INSERT INTO membership_plans "
                "(id, name, description, price, period_days, free_deliveries, "
                "max_per_day, max_delivery_fee, discount_percent, min_order_amount, "
                "max_distance_km, is_active, sort_order, created_at, updated_at) "
                "VALUES (:id, :name, :description, :price, 30, :free, 1, 25, :discount, 150, 6, true, :sort, :now, :now) "
                "ON CONFLICT (name) DO NOTHING"
            ),
            {
                "id": uuid.uuid4(),
                "name": name,
                "description": description,
                "price": price,
                "free": free,
                "discount": discount,
                "sort": free,
                "now": now,
            },
        )


def downgrade() -> None:
    op.drop_constraint("fk_orders_membership_id", "orders", type_="foreignkey")
    op.drop_index("ix_orders_membership_id", table_name="orders")
    op.drop_column("orders", "membership_discount")
    op.drop_column("orders", "membership_id")
    op.drop_index(
        "ix_membership_delivery_uses_order_id",
        table_name="membership_delivery_uses",
    )
    op.drop_index(
        "ix_membership_delivery_uses_membership_id",
        table_name="membership_delivery_uses",
    )
    op.drop_table("membership_delivery_uses")
    op.drop_index("ix_user_memberships_status", table_name="user_memberships")
    op.drop_index("ix_user_memberships_plan_id", table_name="user_memberships")
    op.drop_index("ix_user_memberships_user_id", table_name="user_memberships")
    op.drop_table("user_memberships")
    op.drop_table("membership_plans")
