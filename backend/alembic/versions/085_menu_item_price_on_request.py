"""Precio a cotizar para productos con precio variable.

Revision ID: 085
Revises: 084
Create Date: 2026-12-01
"""
import sqlalchemy as sa
from alembic import op

revision = "085"
down_revision = "084"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "menu_items",
        sa.Column(
            "price_on_request",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.alter_column("menu_items", "price_on_request", server_default=None)


def downgrade() -> None:
    op.drop_column("menu_items", "price_on_request")
