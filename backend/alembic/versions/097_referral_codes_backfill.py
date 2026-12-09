"""Backfill de codigos de referido para usuarios existentes.

Revision ID: 097
Revises: 096
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from alembic import op

revision = "097"
down_revision = "096"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE users SET referral_code = upper(substr(md5(id::text), 1, 8)) "
            "WHERE referral_code IS NULL"
        )
    )


def downgrade() -> None:
    # No se eliminan codigos: son parte de la cuenta del usuario.
    pass
