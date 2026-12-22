from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.favorite_restaurant import FavoriteRestaurant
from app.models.restaurant import Restaurant
from app.models.saved_address import SavedAddress
from app.models.user import User
from app.models.user_cart import UserCart
from app.schemas.auth import UserOut
from app.schemas.common import GeoPoint
from app.schemas.saved_address import SavedAddressCreate, SavedAddressOut, SavedAddressUpdate
from app.services import cart_service
from app.services.schedule_service import open_state_map

router = APIRouter()


def _address_out(addr: SavedAddress) -> SavedAddressOut:
    """Serialize a saved address including its lat/lng."""
    from geoalchemy2.shape import to_shape

    point = to_shape(addr.location)
    return SavedAddressOut(
        id=addr.id,
        user_id=addr.user_id,
        name=addr.name,
        address=addr.address,
        location=GeoPoint(lat=point.y, lng=point.x),
        is_default=addr.is_default,
        notes=addr.notes,
    )


@router.get("/me", response_model=UserOut)
async def get_profile(current_user: User = Depends(get_current_user)):
    return current_user


@router.get("/referrals")
async def get_referrals(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.referral_service import referral_summary

    return await referral_summary(db, current_user)


class CartSnapshot(BaseModel):
    items: list[dict] = Field(default_factory=list, max_length=100)
    restaurant_id: str | None = None
    cart_token: str | None = Field(default=None, max_length=64)


@router.get("/cart")
async def get_cart_snapshot(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(UserCart).where(UserCart.user_id == current_user.id)
    )
    cart = result.scalar_one_or_none()
    if not cart:
        return {"items": [], "restaurant_id": None}
    return {
        "items": cart.payload or [],
        "restaurant_id": str(cart.restaurant_id) if cart.restaurant_id else None,
    }


@router.put("/cart")
async def save_cart_snapshot(
    body: CartSnapshot,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    items = body.items or []
    restaurant_id = await cart_service.resolve_restaurant_id(
        db, body.restaurant_id
    )
    result = await db.execute(
        select(UserCart).where(UserCart.user_id == current_user.id)
    )
    cart = result.scalar_one_or_none()
    if cart:
        cart.payload = items
        cart.restaurant_id = restaurant_id
    else:
        db.add(UserCart(
            user_id=current_user.id,
            payload=items,
            restaurant_id=restaurant_id,
        ))
    await cart_service.sync_anonymous_cart(
        db,
        body.cart_token,
        items,
        restaurant_id,
        user=current_user,
    )
    await db.commit()
    return {
        "items": items,
        "restaurant_id": str(restaurant_id) if restaurant_id else None,
    }


def _require_registered_for_favorites(current_user: User) -> None:
    if current_user.is_guest:
        raise HTTPException(
            status_code=403,
            detail="Inicia sesión para guardar tus negocios favoritos",
        )


@router.get("/favorites")
async def list_favorites(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_registered_for_favorites(current_user)
    rows = (
        await db.execute(
            select(Restaurant)
            .join(
                FavoriteRestaurant,
                FavoriteRestaurant.restaurant_id == Restaurant.id,
            )
            .where(
                FavoriteRestaurant.user_id == current_user.id,
                Restaurant.status == "active",
            )
            .order_by(FavoriteRestaurant.created_at.desc())
        )
    ).scalars().all()
    restaurants = list(rows)
    states = await open_state_map(db, [row.id for row in restaurants])
    result = []
    for row in restaurants:
        state = states.get(row.id)
        sales_paused = bool(state and state.get("sales_paused"))
        is_open_now = bool(row.is_open)
        open_message = ""
        if sales_paused:
            is_open_now = False
            open_message = state["message"] or ""
        elif state and state["has_schedule"] and row.is_open:
            is_open_now = bool(state["is_open_now"])
            open_message = state["message"] or ""
        elif row.business_type in ("rental", "lodging") and not (
            state and state["has_schedule"]
        ):
            is_open_now = bool(row.is_open)
            open_message = (
                "Disponible para reservar" if row.is_open else "No disponible"
            )
        elif state and not state["has_schedule"]:
            is_open_now = False
            open_message = "Sin horario configurado"
        result.append({
            "id": str(row.id),
            "name": row.name,
            "description": row.description,
            "cuisine": row.cuisine,
            "slug": row.slug,
            "logo_url": row.logo_url,
            "rating": float(row.rating or 0),
            "business_type": row.business_type or "restaurant",
            "lodging_type": row.lodging_type,
            "delivery_mode": row.delivery_mode,
            "delivery_fee": float(row.delivery_fee or 0),
            "estimated_delivery_fee": (
                float(row.delivery_fee or 0)
                if row.delivery_mode == "own"
                else None
            ),
            "pickup_enabled": bool(row.pickup_enabled),
            "appointments_enabled": bool(row.appointments_enabled),
            "catalog_enabled": bool(row.catalog_enabled),
            "neighborhood": row.neighborhood,
            "landmark": row.landmark,
            "is_open": bool(row.is_open),
            "is_open_now": is_open_now,
            "open_message": open_message,
            "sales_paused": sales_paused,
            "sales_paused_until": state.get("sales_paused_until") if sales_paused else None,
            "sales_pause_reason": state.get("sales_pause_reason") if sales_paused else None,
            "is_favorite": True,
        })
    return result


@router.post("/favorites/{restaurant_id}")
async def add_favorite(
    restaurant_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_registered_for_favorites(current_user)
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant or restaurant.status != "active":
        raise HTTPException(status_code=404, detail="Negocio no encontrado")
    existing = await db.scalar(
        select(FavoriteRestaurant.id).where(
            FavoriteRestaurant.user_id == current_user.id,
            FavoriteRestaurant.restaurant_id == restaurant_id,
        )
    )
    if not existing:
        db.add(
            FavoriteRestaurant(
                user_id=current_user.id,
                restaurant_id=restaurant_id,
            )
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
    return {"favorite": True, "restaurant_id": str(restaurant_id)}


@router.delete("/favorites/{restaurant_id}")
async def remove_favorite(
    restaurant_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_registered_for_favorites(current_user)
    existing = await db.scalar(
        select(FavoriteRestaurant).where(
            FavoriteRestaurant.user_id == current_user.id,
            FavoriteRestaurant.restaurant_id == restaurant_id,
        )
    )
    if existing:
        await db.delete(existing)
        await db.commit()
    return {"favorite": False, "restaurant_id": str(restaurant_id)}


@router.post("/addresses", response_model=SavedAddressOut, status_code=status.HTTP_201_CREATED)
async def create_address(
    body: SavedAddressCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if body.is_default:
        await db.execute(
            update(SavedAddress)
            .where(SavedAddress.user_id == current_user.id)
            .values(is_default=False)
        )

    addr = SavedAddress(
        user_id=current_user.id,
        name=body.name,
        address=body.address,
        location=f"SRID=4326;POINT({body.location.lng} {body.location.lat})",
        is_default=body.is_default,
        notes=body.notes,
    )
    db.add(addr)
    await db.commit()
    await db.refresh(addr)
    return _address_out(addr)


@router.get("/addresses", response_model=list[SavedAddressOut])
async def list_addresses(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(SavedAddress)
        .where(SavedAddress.user_id == current_user.id)
        .order_by(SavedAddress.is_default.desc(), SavedAddress.created_at.desc())
    )
    return [_address_out(addr) for addr in result.scalars().all()]


@router.get("/addresses/{addr_id}", response_model=SavedAddressOut)
async def get_address(
    addr_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(SavedAddress).where(SavedAddress.id == addr_id, SavedAddress.user_id == current_user.id)
    )
    addr = result.scalar_one_or_none()
    if not addr:
        raise HTTPException(status_code=404, detail="Dirección no encontrada")
    return _address_out(addr)


@router.put("/addresses/{addr_id}", response_model=SavedAddressOut)
async def update_address(
    addr_id: str,
    body: SavedAddressUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(SavedAddress).where(SavedAddress.id == addr_id, SavedAddress.user_id == current_user.id)
    )
    addr = result.scalar_one_or_none()
    if not addr:
        raise HTTPException(status_code=404, detail="Dirección no encontrada")

    if body.is_default:
        await db.execute(
            update(SavedAddress)
            .where(SavedAddress.user_id == current_user.id, SavedAddress.id != addr_id)
            .values(is_default=False)
        )

    if body.name is not None:
        addr.name = body.name
    if body.address is not None:
        addr.address = body.address
    if body.location is not None:
        addr.location = f"SRID=4326;POINT({body.location.lng} {body.location.lat})"
    if body.is_default is not None:
        addr.is_default = body.is_default
    if body.notes is not None:
        addr.notes = body.notes

    await db.commit()
    await db.refresh(addr)
    return _address_out(addr)


@router.delete("/addresses/{addr_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_address(
    addr_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(SavedAddress).where(SavedAddress.id == addr_id, SavedAddress.user_id == current_user.id)
    )
    addr = result.scalar_one_or_none()
    if not addr:
        raise HTTPException(status_code=404, detail="Dirección no encontrada")
    await db.delete(addr)
    await db.commit()
