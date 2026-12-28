"""Atención de reseñas y avisos al negocio.

Revision ID: 120
Revises: 119
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "120"
down_revision = "119"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("reviews", "lodging_reviews"):
        op.add_column(
            table,
            sa.Column("attended_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.add_column(
            table,
            sa.Column("attended_by", postgresql.UUID(as_uuid=True), nullable=True),
        )
        op.create_foreign_key(
            f"fk_{table}_attended_by",
            table,
            "users",
            ["attended_by"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    for table in ("reviews", "lodging_reviews"):
        op.drop_constraint(f"fk_{table}_attended_by", table, type_="foreignkey")
        op.drop_column(table, "attended_by")
        op.drop_column(table, "attended_at")
