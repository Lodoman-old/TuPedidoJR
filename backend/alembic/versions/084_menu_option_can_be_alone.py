"""Permite marcar opciones que no pueden pedirse solas.

Revision ID: 084
Revises: 083
Create Date: 2026-12-01
"""
import sqlalchemy as sa
from alembic import op

revision = "084"
down_revision = "083"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "menu_options",
        sa.Column(
            "can_be_alone",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.alter_column("menu_options", "can_be_alone", server_default=None)


def downgrade() -> None:
    op.drop_column("menu_options", "can_be_alone")
