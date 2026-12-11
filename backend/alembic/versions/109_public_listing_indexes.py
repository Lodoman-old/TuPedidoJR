"""Índices para listados públicos y menús.

Revision ID: 109
Revises: 108
Create Date: 2026-12-11
"""
from alembic import op

revision = "109"
down_revision = "108"
branch_labels = None
depends_on = None

INDEXES = (
    "ix_restaurants_public_listing",
    "ix_menu_items_restaurant_available",
    "ix_menu_categories_restaurant",
    "ix_delivery_persons_available",
)


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_restaurants_public_listing "
        "ON restaurants (status, affiliation_expires_at, business_type) "
        "WHERE status = 'active'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_menu_items_restaurant_available "
        "ON menu_items (restaurant_id, is_available)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_menu_categories_restaurant "
        "ON menu_categories (restaurant_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_delivery_persons_available "
        "ON delivery_persons (is_available) WHERE is_available = true"
    )


def downgrade() -> None:
    for name in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
