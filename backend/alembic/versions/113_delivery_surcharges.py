"""Recargos temporales de reparto y montos congelados en pedidos.

Revision ID: 113
Revises: 112
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "113"
down_revision = "112"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "delivery_surcharges",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.String(30), nullable=False, server_default="other"),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column(
            "amount", sa.Numeric(10, 2), nullable=False, server_default="0"
        ),
        sa.Column(
            "courier_amount", sa.Numeric(10, 2), nullable=False, server_default="0"
        ),
        sa.Column(
            "platform_amount", sa.Numeric(10, 2), nullable=False, server_default="0"
        ),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "active", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deactivated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["deactivated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_delivery_surcharges_active", "delivery_surcharges", ["active"])

    for table in ("orders", "order_groups"):
        op.add_column(
            table,
            sa.Column(
                "surcharge_id", postgresql.UUID(as_uuid=True), nullable=True
            ),
        )
        op.add_column(
            table, sa.Column("surcharge_label", sa.String(80), nullable=True)
        )
        op.add_column(
            table,
            sa.Column(
                "surcharge_total",
                sa.Numeric(10, 2),
                nullable=False,
                server_default="0",
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "surcharge_courier",
                sa.Numeric(10, 2),
                nullable=False,
                server_default="0",
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "surcharge_platform",
                sa.Numeric(10, 2),
                nullable=False,
                server_default="0",
            ),
        )
        op.create_foreign_key(
            f"fk_{table}_surcharge_id_delivery_surcharges",
            table,
            "delivery_surcharges",
            ["surcharge_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(f"ix_{table}_surcharge_id", table, ["surcharge_id"])


def downgrade() -> None:
    for table in ("orders", "order_groups"):
        op.drop_index(f"ix_{table}_surcharge_id", table_name=table)
        op.drop_constraint(
            f"fk_{table}_surcharge_id_delivery_surcharges",
            table,
            type_="foreignkey",
        )
        op.drop_column(table, "surcharge_platform")
        op.drop_column(table, "surcharge_courier")
        op.drop_column(table, "surcharge_total")
        op.drop_column(table, "surcharge_label")
        op.drop_column(table, "surcharge_id")
    op.drop_index("ix_delivery_surcharges_active", table_name="delivery_surcharges")
    op.drop_table("delivery_surcharges")
