"""Integracion BEKA: catalogo externo, mapeo de negocios y referencia de envios.

Revision ID: 095
Revises: 094
Create Date: 2026-12-08
"""
import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "095"
down_revision = "094"
branch_labels = None
depends_on = None


BEKA_SETTINGS = [
    (
        "BEKA_API_KEY",
        "04680413fa644de8d22cf0632423fec597ad2b5df1e13085",
        "API key que BEKA envia en X-Api-Key",
    ),
    (
        "BEKA_WEBHOOK_URL",
        "https://wl8dr1jp1qptcjkmr4bzskvc.31.97.12.7.sslip.io/api/tupedido/webhook",
        "URL del webhook saliente de BEKA",
    ),
    (
        "BEKA_WEBHOOK_SECRET",
        "ec7feedb523dd4bafb69c7ac07f097d7",
        "Secreto enviado a BEKA en X-Beka-Secret",
    ),
    (
        "BEKA_PLATFORM_FEE",
        "15.0",
        "Comision fija que se carga a BEKA por envio de solo reparto",
    ),
]


def upgrade() -> None:
    op.add_column("menu_items", sa.Column("external_sku", sa.String(100), nullable=True))
    op.add_column(
        "menu_items",
        sa.Column(
            "availability_status",
            sa.String(20),
            nullable=False,
            server_default="in_stock",
        ),
    )
    op.add_column(
        "menu_items",
        sa.Column("lead_time_days", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_menu_items_external_sku", "menu_items", ["external_sku"])
    op.create_unique_constraint(
        "uq_menu_items_restaurant_external_sku",
        "menu_items",
        ["restaurant_id", "external_sku"],
    )

    op.add_column(
        "shipments",
        sa.Column("external_reference", sa.String(120), nullable=True),
    )
    op.create_index(
        "ix_shipments_external_reference", "shipments", ["external_reference"]
    )
    op.create_unique_constraint(
        "uq_shipments_store_external_reference",
        "shipments",
        ["store_id", "external_reference"],
    )

    op.create_table(
        "integration_businesses",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("external_id", sa.String(100), nullable=False),
        sa.Column("restaurant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["restaurant_id"], ["restaurants.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "external_id",
            name="uq_integration_businesses_provider_external",
        ),
    )
    op.create_index(
        "ix_integration_businesses_provider",
        "integration_businesses",
        ["provider"],
    )
    op.create_index(
        "ix_integration_businesses_external_id",
        "integration_businesses",
        ["external_id"],
    )
    op.create_index(
        "ix_integration_businesses_restaurant_id",
        "integration_businesses",
        ["restaurant_id"],
    )

    now = datetime.now(timezone.utc)
    for key, value, description in BEKA_SETTINGS:
        op.get_bind().execute(
            sa.text(
                "INSERT INTO settings (id, key, value, description, created_at, updated_at) "
                "VALUES (:id, :key, :value, :description, :now, :now) "
                "ON CONFLICT (key) DO NOTHING"
            ),
            {
                "id": uuid.uuid4(),
                "key": key,
                "value": value,
                "description": description,
                "now": now,
            },
        )


def downgrade() -> None:
    op.drop_index(
        "ix_integration_businesses_restaurant_id",
        table_name="integration_businesses",
    )
    op.drop_index(
        "ix_integration_businesses_external_id",
        table_name="integration_businesses",
    )
    op.drop_index(
        "ix_integration_businesses_provider",
        table_name="integration_businesses",
    )
    op.drop_table("integration_businesses")

    op.drop_constraint(
        "uq_shipments_store_external_reference",
        "shipments",
        type_="unique",
    )
    op.drop_index("ix_shipments_external_reference", table_name="shipments")
    op.drop_column("shipments", "external_reference")

    op.drop_constraint(
        "uq_menu_items_restaurant_external_sku",
        "menu_items",
        type_="unique",
    )
    op.drop_index("ix_menu_items_external_sku", table_name="menu_items")
    op.drop_column("menu_items", "lead_time_days")
    op.drop_column("menu_items", "availability_status")
    op.drop_column("menu_items", "external_sku")

    op.execute(
        sa.text(
            "DELETE FROM settings WHERE key IN ("
            "'BEKA_API_KEY','BEKA_WEBHOOK_URL','BEKA_WEBHOOK_SECRET','BEKA_PLATFORM_FEE'"
            ")"
        )
    )
