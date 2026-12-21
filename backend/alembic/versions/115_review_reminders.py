"""Recordatorios automáticos de reseña después de entregar.

Revision ID: 115
Revises: 114
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op

revision = "115"
down_revision = "114"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column("review_requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "orders",
        sa.Column(
            "review_reminder_sent_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "orders",
        sa.Column(
            "review_points_awarded",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    # Los pedidos entregados antes de esta función no reciben recordatorios retroactivos.
    op.execute(
        "UPDATE orders SET review_requested_at = COALESCE(delivered_at, placed_at) "
        "WHERE status = 'delivered'"
    )
    op.create_index(
        "ix_orders_review_requested_at", "orders", ["review_requested_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_orders_review_requested_at", table_name="orders")
    op.drop_column("orders", "review_points_awarded")
    op.drop_column("orders", "review_reminder_sent_at")
    op.drop_column("orders", "review_requested_at")
