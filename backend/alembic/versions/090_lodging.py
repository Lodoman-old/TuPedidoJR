"""Alojamiento: hoteles, casas, cabañas y departamentos.

Revision ID: 090
Revises: 089
Create Date: 2026-12-05
"""
import sqlalchemy as sa
from alembic import op

revision = "090"
down_revision = "089"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("restaurants", sa.Column("lodging_type", sa.String(20), nullable=True))
    op.add_column("restaurants", sa.Column("neighborhood", sa.String(120), nullable=True))
    op.add_column("restaurants", sa.Column("landmark", sa.String(200), nullable=True))
    op.create_index("ix_restaurants_lodging_type", "restaurants", ["lodging_type"])

    op.add_column(
        "business_services",
        sa.Column("capacity_adults", sa.Integer(), nullable=False, server_default="2"),
    )
    op.add_column(
        "business_services",
        sa.Column("capacity_children", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "business_services",
        sa.Column("bedrooms", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "business_services",
        sa.Column("bathrooms", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "business_services",
        sa.Column("beds", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("business_services", sa.Column("amenities", sa.Text(), nullable=True))
    op.add_column(
        "business_services",
        sa.Column("min_nights", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "business_services",
        sa.Column("check_in_time", sa.Time(), nullable=False, server_default="15:00"),
    )
    op.add_column(
        "business_services",
        sa.Column("check_out_time", sa.Time(), nullable=False, server_default="12:00"),
    )
    op.add_column(
        "business_services",
        sa.Column("cleaning_fee", sa.Numeric(10, 2), nullable=False, server_default="0"),
    )
    op.add_column(
        "business_services",
        sa.Column("security_deposit", sa.Numeric(10, 2), nullable=False, server_default="0"),
    )
    op.add_column("business_services", sa.Column("image_url", sa.Text(), nullable=True))

    op.add_column(
        "rental_bookings",
        sa.Column("booking_kind", sa.String(20), nullable=False, server_default="rental"),
    )
    op.add_column(
        "rental_bookings",
        sa.Column("adults", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "rental_bookings",
        sa.Column("children", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "rental_bookings",
        sa.Column("payment_method", sa.String(20), nullable=False, server_default="cash"),
    )
    op.add_column("rental_bookings", sa.Column("arrival_time", sa.String(10), nullable=True))
    op.create_index("ix_rental_bookings_booking_kind", "rental_bookings", ["booking_kind"])

    for table, columns in (
        (
            "business_services",
            [
                "capacity_adults",
                "capacity_children",
                "bedrooms",
                "bathrooms",
                "beds",
                "min_nights",
                "check_in_time",
                "check_out_time",
                "cleaning_fee",
                "security_deposit",
            ],
        ),
        (
            "rental_bookings",
            ["booking_kind", "adults", "children", "payment_method"],
        ),
    ):
        for column in columns:
            op.alter_column(table, column, server_default=None)


def downgrade() -> None:
    op.drop_index("ix_rental_bookings_booking_kind", table_name="rental_bookings")
    for column in ("arrival_time", "payment_method", "children", "adults", "booking_kind"):
        op.drop_column("rental_bookings", column)

    for column in (
        "image_url",
        "security_deposit",
        "cleaning_fee",
        "check_out_time",
        "check_in_time",
        "min_nights",
        "amenities",
        "beds",
        "bathrooms",
        "bedrooms",
        "capacity_children",
        "capacity_adults",
    ):
        op.drop_column("business_services", column)

    op.drop_index("ix_restaurants_lodging_type", table_name="restaurants")
    for column in ("landmark", "neighborhood", "lodging_type"):
        op.drop_column("restaurants", column)
