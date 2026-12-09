"""Inventario opcional por negocio y movimientos de stock.

Revision ID: 099
Revises: 098
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "099"
down_revision = "098"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "restaurants",
        sa.Column(
            "inventory_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.alter_column("restaurants", "inventory_enabled", server_default=None)

    op.add_column("menu_items", sa.Column("stock_quantity", sa.Integer(), nullable=True))
    op.add_column(
        "menu_items",
        sa.Column(
            "low_stock_threshold",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "menu_items",
        sa.Column("low_stock_alerted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.alter_column("menu_items", "low_stock_threshold", server_default=None)

    op.create_table(
        "menu_item_stock_movements",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("menu_item_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["menu_item_id"], ["menu_items.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_menu_item_stock_movements_menu_item_id",
        "menu_item_stock_movements",
        ["menu_item_id"],
    )
    op.create_index(
        "ix_menu_item_stock_movements_order_id",
        "menu_item_stock_movements",
        ["order_id"],
    )
    op.create_index(
        "ix_menu_item_stock_movements_reason",
        "menu_item_stock_movements",
        ["reason"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_menu_item_stock_movements_reason",
        table_name="menu_item_stock_movements",
    )
    op.drop_index(
        "ix_menu_item_stock_movements_order_id",
        table_name="menu_item_stock_movements",
    )
    op.drop_index(
        "ix_menu_item_stock_movements_menu_item_id",
        table_name="menu_item_stock_movements",
    )
    op.drop_table("menu_item_stock_movements")
    op.drop_column("menu_items", "low_stock_alerted_at")
    op.drop_column("menu_items", "low_stock_threshold")
    op.drop_column("menu_items", "stock_quantity")
    op.drop_column("restaurants", "inventory_enabled")
