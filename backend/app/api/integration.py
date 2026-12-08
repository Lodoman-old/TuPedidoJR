"""API de integración con BEKA (Beka Nice!)."""
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.integration_business import IntegrationBusiness
from app.models.restaurant import Restaurant
from app.schemas.beka import (
    BekaBusinessLinkIn,
    BekaCatalogIn,
    BekaShipmentIn,
)
from app.services import beka_service

router = APIRouter(prefix="/api/integracion", tags=["Integración BEKA"])


async def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    db: AsyncSession = Depends(get_db),
) -> None:
    if not await beka_service.validate_api_key(db, x_api_key):
        raise HTTPException(status_code=401, detail="API key inválida")


@router.put("/catalogo")
async def put_catalog(
    body: BekaCatalogIn,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_api_key),
):
    return {"items": await beka_service.upsert_catalog(db, body)}


@router.post("/envios")
async def create_shipment(
    body: BekaShipmentIn,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_api_key),
):
    return await beka_service.create_delivery_shipment(db, body)


@router.get("/pedidos")
async def list_orders(
    negocio_id: UUID,
    desde: datetime,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_api_key),
):
    restaurant = await beka_service.resolve_business(db, negocio_id)
    if desde.tzinfo is None:
        desde = desde.replace(tzinfo=timezone.utc)
    return {"pedidos": await beka_service.get_orders(db, restaurant.id, desde)}


@router.put("/negocios/{negocio_id}")
async def link_business(
    negocio_id: UUID,
    body: BekaBusinessLinkIn,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_api_key),
):
    if not body.restaurant_id and not body.restaurant_slug:
        raise HTTPException(
            status_code=400,
            detail="Indica restaurant_id o restaurant_slug",
        )
    return await beka_service.link_business(
        db,
        negocio_id,
        restaurant_id=body.restaurant_id,
        restaurant_slug=body.restaurant_slug,
    )


@router.get("/negocios")
async def list_businesses(
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_api_key),
):
    rows = (
        await db.execute(
            select(IntegrationBusiness, Restaurant)
            .join(Restaurant, Restaurant.id == IntegrationBusiness.restaurant_id)
            .where(IntegrationBusiness.provider == "beka")
            .order_by(IntegrationBusiness.created_at)
        )
    ).all()
    return {
        "negocios": [
            {
                "negocio_id": mapping.external_id,
                "restaurant_id": str(mapping.restaurant_id),
                "restaurant_name": restaurant.name,
                "restaurant_slug": restaurant.slug,
            }
            for mapping, restaurant in rows
        ]
    }
