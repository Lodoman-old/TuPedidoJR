"""Tope mensual para el descuento porcentual de membresías.

Revision ID: 110
Revises: 109
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op

revision = "110"
down_revision = "109"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "membership_plans",
        sa.Column(
            "max_discount_per_period",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
    )
    op.execute(
        """
        UPDATE membership_plans
        SET max_discount_per_period = CASE
            WHEN name = 'Envío Plus' THEN 20.00
            WHEN name = 'Envío Pro' THEN 35.00
            ELSE 0.00
        END
        """
    )
    op.execute(
        "UPDATE membership_plans "
        "SET description = '4 envíos gratis al mes + 5% de descuento (hasta $20 al mes)' "
        "WHERE name = 'Envío Plus'"
    )
    op.execute(
        "UPDATE membership_plans "
        "SET description = '6 envíos gratis al mes + 5% de descuento (hasta $35 al mes)' "
        "WHERE name = 'Envío Pro'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE membership_plans "
        "SET description = '4 envíos gratis al mes + 5% de descuento' "
        "WHERE name = 'Envío Plus'"
    )
    op.execute(
        "UPDATE membership_plans "
        "SET description = '6 envíos gratis al mes + 5% de descuento' "
        "WHERE name = 'Envío Pro'"
    )
    op.drop_column("membership_plans", "max_discount_per_period")
