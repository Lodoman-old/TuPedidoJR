"""Fotos y respuestas del negocio en resenas.

Revision ID: 101
Revises: 100
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "101"
down_revision = "100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("reviews", "lodging_reviews"):
        op.add_column(
            table,
            sa.Column(
                "photos",
                postgresql.JSONB(),
                nullable=False,
                server_default=sa.text("'[]'::jsonb"),
            ),
        )
        op.alter_column(table, "photos", server_default=None)
        op.add_column(table, sa.Column("reply", sa.Text(), nullable=True))
        op.add_column(
            table, sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True)
        )
        op.add_column(
            table, sa.Column("replied_by", postgresql.UUID(as_uuid=True), nullable=True)
        )
        op.create_foreign_key(
            f"fk_{table}_replied_by",
            table,
            "users",
            ["replied_by"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    for table in ("reviews", "lodging_reviews"):
        op.drop_constraint(f"fk_{table}_replied_by", table, type_="foreignkey")
        op.drop_column(table, "replied_by")
        op.drop_column(table, "replied_at")
        op.drop_column(table, "reply")
        op.drop_column(table, "photos")
