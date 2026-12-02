"""Precio abierto capturado por el negocio al cobrar.

Revision ID: 086
Revises: 085
Create Date: 2026-12-01
"""
import sqlalchemy as sa
from alembic import op

revision = "086"
down_revision = "085"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "menu_items",
        sa.Column("open_price", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "menu_items",
        sa.Column("price_note", sa.String(100), nullable=True),
    )
    op.add_column(
        "orders",
        sa.Column("prices_pending", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "order_items",
        sa.Column("price_pending", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "order_items",
        sa.Column("open_price", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.alter_column("menu_items", "open_price", server_default=None)
    op.alter_column("orders", "prices_pending", server_default=None)
    op.alter_column("order_items", "price_pending", server_default=None)
    op.alter_column("order_items", "open_price", server_default=None)


def downgrade() -> None:
    op.drop_column("order_items", "open_price")
    op.drop_column("order_items", "price_pending")
    op.drop_column("orders", "prices_pending")
    op.drop_column("menu_items", "price_note")
    op.drop_column("menu_items", "open_price")
