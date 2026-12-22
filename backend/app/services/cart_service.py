"""Carrito anónimo persistente, contacto del invitado y fusión de carritos."""
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.analytics_event import AnalyticsEvent
from app.models.anonymous_cart import AnonymousCart
from app.models.restaurant import Restaurant
from app.models.user import User
from app.models.user_cart import UserCart


def normalize_cart_token(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(uuid.UUID(str(value).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


async def resolve_restaurant_id(
    db: AsyncSession, value: str | None
) -> uuid.UUID | None:
    if not value:
        return None
    try:
        restaurant_id = uuid.UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        return None
    exists = await db.scalar(
        select(Restaurant.id).where(Restaurant.id == restaurant_id)
    )
    return restaurant_id if exists else None


async def get_anonymous_cart(
    db: AsyncSession, token: str | None
) -> AnonymousCart | None:
    normalized = normalize_cart_token(token)
    if not normalized:
        return None
    return await db.scalar(
        select(AnonymousCart).where(AnonymousCart.token == normalized)
    )


def _line_key(item: dict) -> str:
    if item.get("line_key"):
        return str(item["line_key"])
    options = item.get("option_ids") or []
    try:
        normalized_options = sorted(str(value) for value in options)
    except TypeError:
        normalized_options = [str(value) for value in options]
    menu_id = item.get("menu_item_id") or item.get("id") or ""
    return f"{menu_id}|{','.join(normalized_options)}"


def merge_cart_items(
    existing: list[dict] | None, incoming: list[dict] | None
) -> list[dict]:
    merged = [dict(item) for item in (existing or []) if isinstance(item, dict)]
    index_by_key: dict[str, int] = {}
    for index, item in enumerate(merged):
        index_by_key.setdefault(_line_key(item), index)
    for item in incoming or []:
        if not isinstance(item, dict):
            continue
        key = _line_key(item)
        if key in index_by_key:
            target = merged[index_by_key[key]]
            try:
                quantity = int(target.get("quantity") or 0) + int(
                    item.get("quantity") or 1
                )
            except (TypeError, ValueError):
                quantity = 1
            target["quantity"] = max(1, min(quantity, 99))
        else:
            copy = dict(item)
            try:
                copy["quantity"] = max(1, min(int(copy.get("quantity") or 1), 99))
            except (TypeError, ValueError):
                copy["quantity"] = 1
            merged.append(copy)
            index_by_key[key] = len(merged) - 1
    return merged


def _same_restaurant(first, second) -> bool:
    first_id = str(first) if first else None
    second_id = str(second) if second else None
    return first_id == second_id


async def sync_anonymous_cart(
    db: AsyncSession,
    token: str | None,
    items: list[dict],
    restaurant_id,
    user: User | None = None,
) -> AnonymousCart | None:
    normalized = normalize_cart_token(token)
    if not normalized:
        return None
    cart = await db.scalar(
        select(AnonymousCart).where(AnonymousCart.token == normalized)
    )
    if not items:
        if cart:
            await db.delete(cart)
        return None
    if not cart:
        cart = AnonymousCart(
            token=normalized,
            payload=list(items),
            restaurant_id=restaurant_id,
        )
        db.add(cart)
    else:
        cart.payload = list(items)
        cart.restaurant_id = restaurant_id
        cart.reminder_sent_at = None
        cart.reminder_channel = None
    if user is not None:
        cart.user_id = user.id
        if user.phone:
            cart.phone = user.phone
            cart.phone_verified = bool(user.phone_verified)
    return cart


async def attach_contact(
    db: AsyncSession,
    token: str | None,
    user: User,
    whatsapp_opt_in: bool | None = None,
) -> AnonymousCart | None:
    cart = await get_anonymous_cart(db, token)
    if not cart:
        return None
    cart.user_id = user.id
    if user.phone:
        cart.phone = user.phone
        cart.phone_verified = bool(user.phone_verified)
    else:
        cart.phone = None
        cart.phone_verified = False
    if whatsapp_opt_in is not None:
        cart.whatsapp_opt_in = bool(whatsapp_opt_in)
    return cart


async def delete_anonymous_cart(
    db: AsyncSession, token: str | None
) -> bool:
    cart = await get_anonymous_cart(db, token)
    if not cart:
        return False
    try:
        db.add(
            AnalyticsEvent(
                restaurant_id=cart.restaurant_id,
                user_id=cart.user_id,
                event_type="cart_recovered",
                path="/web/cart",
                event_data={
                    "reminded": bool(cart.reminder_sent_at),
                    "channel": cart.reminder_channel or "",
                },
            )
        )
    except Exception:
        pass
    await db.delete(cart)
    await db.flush()
    return True


async def sync_contact_for_user(db: AsyncSession, user: User) -> None:
    rows = await db.execute(
        select(AnonymousCart).where(AnonymousCart.user_id == user.id)
    )
    for cart in rows.scalars().all():
        if user.phone:
            cart.phone = user.phone
            cart.phone_verified = bool(user.phone_verified)
        else:
            cart.phone = None
            cart.phone_verified = False


async def claim_anonymous_cart(
    db: AsyncSession, token: str | None, user: User
) -> dict:
    normalized = normalize_cart_token(token)
    if not normalized:
        return {"items": [], "restaurant_id": None, "claimed": False}
    anon = await db.scalar(
        select(AnonymousCart).where(AnonymousCart.token == normalized)
    )
    if not anon:
        return {"items": [], "restaurant_id": None, "claimed": False}
    anon_items = [item for item in (anon.payload or []) if isinstance(item, dict)]
    user_cart = await db.scalar(
        select(UserCart).where(UserCart.user_id == user.id)
    )
    already_linked = anon.user_id == user.id
    if user_cart is None and anon_items and not already_linked:
        user_cart = UserCart(
            user_id=user.id,
            payload=anon_items,
            restaurant_id=anon.restaurant_id,
        )
        db.add(user_cart)
    elif user_cart is not None and anon_items and not already_linked:
        existing = [
            item for item in (user_cart.payload or []) if isinstance(item, dict)
        ]
        if existing == anon_items:
            pass
        elif not existing:
            user_cart.payload = anon_items
            user_cart.restaurant_id = anon.restaurant_id
        elif _same_restaurant(user_cart.restaurant_id, anon.restaurant_id):
            user_cart.payload = merge_cart_items(existing, anon_items)
            if not user_cart.restaurant_id:
                user_cart.restaurant_id = anon.restaurant_id
        elif (
            anon.updated_at
            and user_cart.updated_at
            and anon.updated_at > user_cart.updated_at
        ):
            user_cart.payload = anon_items
            user_cart.restaurant_id = anon.restaurant_id
    if user_cart is not None:
        await db.flush()
        anon.payload = list(user_cart.payload or [])
        anon.restaurant_id = user_cart.restaurant_id
    elif already_linked:
        anon.payload = []
        anon.restaurant_id = None
    anon.user_id = user.id
    if user.phone:
        anon.phone = user.phone
        anon.phone_verified = bool(user.phone_verified)
    await db.flush()
    return {
        "items": list(user_cart.payload or []) if user_cart else [],
        "restaurant_id": (
            str(user_cart.restaurant_id)
            if user_cart and user_cart.restaurant_id
            else None
        ),
        "claimed": True,
    }
