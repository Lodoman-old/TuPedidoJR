"""Renovación anticipada y recordatorios de membresía.

Revision ID: 117
Revises: 116
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "117"
down_revision = "116"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_memberships",
        sa.Column("renewal_of_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "user_memberships",
        sa.Column(
            "renewal_reminder_sent_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_user_memberships_renewal_of_id",
        "user_memberships",
        "user_memberships",
        ["renewal_of_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_user_memberships_renewal_of_id",
        "user_memberships",
        ["renewal_of_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_user_memberships_renewal_of_id", table_name="user_memberships"
    )
    op.drop_constraint(
        "fk_user_memberships_renewal_of_id",
        "user_memberships",
        type_="foreignkey",
    )
    op.drop_column("user_memberships", "renewal_reminder_sent_at")
    op.drop_column("user_memberships", "renewal_of_id")
