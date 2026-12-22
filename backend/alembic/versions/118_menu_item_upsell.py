"""Productos sugeridos como complemento en el carrito.

Revision ID: 118
Revises: 117
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "118"
down_revision = "117"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "menu_items",
        sa.Column(
            "is_upsell",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("menu_items", "is_upsell")
