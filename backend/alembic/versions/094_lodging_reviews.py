"""Reseñas de estancias de alojamiento.

Revision ID: 094
Revises: 093
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "094"
down_revision = "093"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lodging_reviews",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("booking_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restaurant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["booking_id"], ["rental_bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["restaurant_id"], ["restaurants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("booking_id", name="uq_lodging_reviews_booking_id"),
    )
    op.create_index("ix_lodging_reviews_booking_id", "lodging_reviews", ["booking_id"])
    op.create_index("ix_lodging_reviews_restaurant_id", "lodging_reviews", ["restaurant_id"])
    op.create_index("ix_lodging_reviews_user_id", "lodging_reviews", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_lodging_reviews_user_id", table_name="lodging_reviews")
    op.drop_index("ix_lodging_reviews_restaurant_id", table_name="lodging_reviews")
    op.drop_index("ix_lodging_reviews_booking_id", table_name="lodging_reviews")
    op.drop_table("lodging_reviews")
