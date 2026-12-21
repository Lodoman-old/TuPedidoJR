"""Carrito anónimo persistente por dispositivo."""
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.services import cart_service

router = APIRouter()


class AnonymousCartIn(BaseModel):
    items: list[dict] = Field(default_factory=list, max_length=100)
    restaurant_id: str | None = None


@router.get("/anonymous/{token}")
async def get_anonymous_cart(
    token: UUID,
    db: AsyncSession = Depends(get_db),
):
    cart = await cart_service.get_anonymous_cart(db, str(token))
    if not cart:
        return {"items": [], "restaurant_id": None}
    return {
        "items": cart.payload or [],
        "restaurant_id": str(cart.restaurant_id) if cart.restaurant_id else None,
    }


@router.put("/anonymous/{token}")
async def save_anonymous_cart(
    token: UUID,
    body: AnonymousCartIn,
    db: AsyncSession = Depends(get_db),
):
    items = body.items or []
    restaurant_id = await cart_service.resolve_restaurant_id(
        db, body.restaurant_id
    )
    cart = await cart_service.sync_anonymous_cart(
        db, str(token), items, restaurant_id
    )
    await db.commit()
    if not cart:
        return {"items": [], "restaurant_id": None}
    return {
        "items": cart.payload or [],
        "restaurant_id": str(cart.restaurant_id) if cart.restaurant_id else None,
    }


@router.delete("/anonymous/{token}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_anonymous_cart(
    token: UUID,
    db: AsyncSession = Depends(get_db),
):
    cart = await cart_service.get_anonymous_cart(db, str(token))
    if cart:
        await db.delete(cart)
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/anonymous/{token}/claim")
async def claim_anonymous_cart(
    token: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await cart_service.claim_anonymous_cart(db, str(token), current_user)
    await db.commit()
    return result
