"""Esquemas para pedidos multinegocio."""
from decimal import Decimal

from pydantic import BaseModel, Field

from app.schemas.common import GeoPoint
from app.schemas.order import OrderItemCreate


class MultiBusinessInput(BaseModel):
    restaurant_id: str
    items: list[OrderItemCreate] = Field(..., min_length=1)
    coupon_code: str | None = Field(default=None, max_length=50)


class MultiOrderPreviewIn(BaseModel):
    businesses: list[MultiBusinessInput] = Field(..., min_length=1)
    delivery_address: str | None = Field(default=None, min_length=5, max_length=600)
    delivery_location: GeoPoint | None = None
    notes: str | None = Field(default=None, max_length=1000)
    payment_method: str = "cash"
    tip_amount: Decimal = Field(default=Decimal("0"), ge=0, le=1000)
    points_to_redeem: int = Field(default=0, ge=0, le=100000)
    delivery_street: str | None = Field(default=None, max_length=300)
    delivery_neighborhood: str | None = Field(default=None, max_length=120)
    delivery_postal_code: str | None = Field(default=None, max_length=10)
    pin_confirmed: bool = False


class MultiOrderCreateIn(MultiOrderPreviewIn):
    cart_token: str | None = Field(default=None, max_length=64)
