"""Pedido padre para pedidos multinegocio.

Revision ID: 112
Revises: 111
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op
from geoalchemy2 import Geography
from sqlalchemy.dialects import postgresql

revision = "112"
down_revision = "111"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_groups",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("delivery_address", sa.Text(), nullable=False),
        sa.Column(
            "delivery_location",
            Geography(geometry_type="POINT", srid=4326),
            nullable=False,
        ),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("subtotal", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column(
            "delivery_total", sa.Numeric(10, 2), nullable=False, server_default="0"
        ),
        sa.Column(
            "service_fee", sa.Numeric(10, 2), nullable=False, server_default="0"
        ),
        sa.Column(
            "guest_service_fee",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "tip_amount", sa.Numeric(10, 2), nullable=False, server_default="0"
        ),
        sa.Column(
            "loyalty_discount",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "referral_credit_amount",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
        sa.Column("membership_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "membership_discount",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
        sa.Column("total", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column(
            "payment_method",
            sa.String(10),
            nullable=False,
            server_default="transfer",
        ),
        sa.Column(
            "payment_status",
            sa.String(20),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("transfer_tracking_key", sa.String(30), nullable=True),
        sa.Column("cep_status", sa.String(20), nullable=True),
        sa.Column("cep_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cep_sender_bank", sa.String(80), nullable=True),
        sa.Column("cep_receiver_bank", sa.String(80), nullable=True),
        sa.Column(
            "cep_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("cancellation_reason", sa.Text(), nullable=True),
        sa.Column(
            "refund_amount", sa.Numeric(10, 2), nullable=False, server_default="0"
        ),
        sa.Column(
            "refund_status",
            sa.String(20),
            nullable=False,
            server_default="none",
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(
            ["membership_id"], ["user_memberships.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["cancelled_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_order_groups_user_id", "order_groups", ["user_id"])
    op.create_index("ix_order_groups_status", "order_groups", ["status"])
    op.create_index(
        "ix_order_groups_membership_id", "order_groups", ["membership_id"]
    )
    op.create_index(
        "ix_order_groups_transfer_tracking_key",
        "order_groups",
        ["transfer_tracking_key"],
        unique=True,
    )

    op.add_column(
        "orders",
        sa.Column("parent_order_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index("ix_orders_parent_order_id", "orders", ["parent_order_id"])
    op.create_foreign_key(
        "fk_orders_parent_order_id_order_groups",
        "orders",
        "order_groups",
        ["parent_order_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_orders_parent_order_id_order_groups", "orders", type_="foreignkey"
    )
    op.drop_index("ix_orders_parent_order_id", table_name="orders")
    op.drop_column("orders", "parent_order_id")

    op.drop_index(
        "ix_order_groups_transfer_tracking_key", table_name="order_groups"
    )
    op.drop_index("ix_order_groups_membership_id", table_name="order_groups")
    op.drop_index("ix_order_groups_status", table_name="order_groups")
    op.drop_index("ix_order_groups_user_id", table_name="order_groups")
    op.drop_table("order_groups")
