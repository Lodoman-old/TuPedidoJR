"""Clientes invitados, verificación de WhatsApp y cargo por servicio.

Revision ID: 082
Revises: 081
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "082"
down_revision = "081"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_guest",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_index("ix_users_is_guest", "users", ["is_guest"])

    op.add_column(
        "orders",
        sa.Column(
            "guest_service_fee",
            sa.Numeric(10, 2),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    op.create_table(
        "phone_verifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column("code_hash", sa.String(length=128), nullable=False),
        sa.Column("code_plain", sa.String(length=10), nullable=True),
        sa.Column(
            "purpose",
            sa.String(length=30),
            nullable=False,
            server_default="guest_checkout",
        ),
        sa.Column(
            "provider",
            sa.String(length=20),
            nullable=False,
            server_default="manual",
        ),
        sa.Column("provider_message_id", sa.String(length=100), nullable=True),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "attempts", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column(
            "max_attempts", sa.Integer(), nullable=False, server_default="5"
        ),
        sa.Column(
            "expires_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column("ip", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_phone_verifications_user_id",
        "phone_verifications",
        ["user_id"],
    )
    op.create_index(
        "ix_phone_verifications_phone", "phone_verifications", ["phone"]
    )
    op.create_index(
        "ix_phone_verifications_status",
        "phone_verifications",
        ["status"],
    )


def downgrade() -> None:
    op.drop_table("phone_verifications")
    op.drop_column("orders", "guest_service_fee")
    op.drop_index("ix_users_is_guest", table_name="users")
    op.drop_column("users", "is_guest")
