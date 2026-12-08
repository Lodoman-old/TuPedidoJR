from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


class BekaCatalogItemIn(BaseModel):
    sku: str = Field(min_length=1, max_length=100)
    nombre: str = Field(min_length=1, max_length=150)
    precio: Decimal = Field(ge=0)
    imagen: str | None = None
    availability_status: str = Field(
        default="in_stock", pattern="^(in_stock|preorder|out_of_stock)$"
    )
    lead_time_days: int = Field(default=0, ge=0, le=365)


class BekaCatalogIn(BaseModel):
    negocio_id: UUID
    reemplazar: bool = False
    items: list[BekaCatalogItemIn] = []


class BekaClientIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=150)
    telefono: str = Field(min_length=1, max_length=30)
    direccion: str = Field(min_length=5, max_length=500)
    lat: float | None = None
    lng: float | None = None


class BekaShipmentIn(BaseModel):
    negocio_id: UUID
    referencia: str = Field(min_length=1, max_length=120)
    cliente: BekaClientIn
    subtotal_producto: Decimal = Field(default=Decimal("0"), ge=0)
    cobrar_envio: bool = True
    notas: str | None = Field(default=None, max_length=1000)


class BekaOrderItemOut(BaseModel):
    sku: str
    nombre: str
    cantidad: int
    precio_unitario: Decimal


class BekaOrderOut(BaseModel):
    order_id: UUID
    cliente: dict
    items: list[BekaOrderItemOut]
    subtotal: Decimal
    envio: Decimal
    descuento: Decimal
    total: Decimal
    pagado: bool
    estado: str
    metodo_pago: str
    comision_plataforma: Decimal
    fecha: datetime | None


class BekaOrdersOut(BaseModel):
    pedidos: list[BekaOrderOut]


class BekaBusinessLinkIn(BaseModel):
    restaurant_id: UUID | None = None
    restaurant_slug: str | None = None
