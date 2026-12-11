"""Índices de rendimiento para pedidos.

Revision ID: 108
Revises: 107
Create Date: 2026-12-11
"""
from alembic import op

revision = "108"
down_revision = "107"
branch_labels = None
depends_on = None

INDEXES = (
    "ix_orders_user_created",
    "ix_orders_restaurant_created",
    "ix_orders_courier_created",
    "ix_orders_status_active",
    "ix_orders_available_courier",
)


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_orders_user_created "
        "ON orders (user_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_orders_restaurant_created "
        "ON orders (restaurant_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_orders_courier_created "
        "ON orders (delivery_person_id, created_at DESC) "
        "WHERE delivery_person_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_orders_status_active "
        "ON orders (status, created_at DESC) "
        "WHERE status IN ("
        "'pending', 'confirmed', 'preparing', 'ready', "
        "'awaiting_courier', 'picked_up', 'in_delivery'"
        ")"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_orders_available_courier "
        "ON orders (created_at DESC) "
        "WHERE delivery_person_id IS NULL "
        "AND admin_delivery = false "
        "AND delivery_mode = 'platform'"
    )


def downgrade() -> None:
    for name in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
