"""Negocios favoritos de clientes.

Revision ID: 116
Revises: 115
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "116"
down_revision = "115"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "favorite_restaurants",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restaurant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["restaurant_id"], ["restaurants.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "restaurant_id",
            name="uq_favorite_restaurants_user_restaurant",
        ),
    )
    op.create_index(
        "ix_favorite_restaurants_user_id", "favorite_restaurants", ["user_id"]
    )
    op.create_index(
        "ix_favorite_restaurants_restaurant_id",
        "favorite_restaurants",
        ["restaurant_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_favorite_restaurants_restaurant_id", table_name="favorite_restaurants"
    )
    op.drop_index(
        "ix_favorite_restaurants_user_id", table_name="favorite_restaurants"
    )
    op.drop_table("favorite_restaurants")
