"""Inventario opcional: reserva al pedir y restauración al cancelar."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.menu_item import MenuItem
from app.models.menu_item_stock_movement import MenuItemStockMovement
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.models.user import User

logger = logging.getLogger(__name__)


async def _alert_low_stock(
    db: AsyncSession,
    restaurant: Restaurant,
    item: MenuItem,
) -> None:
    threshold = int(item.low_stock_threshold or 0)
    stock = int(item.stock_quantity or 0)
    if stock > threshold:
        return
    now = datetime.now(timezone.utc)
    if item.low_stock_alerted_at and now - item.low_stock_alerted_at < timedelta(hours=24):
        return
    if not restaurant.owner_id:
        return
    title = "Producto agotado" if stock <= 0 else "Stock bajo"
    body = (
        f"{item.name} se agotó."
        if stock <= 0
        else f"{item.name}: quedan {stock} unidades."
    )
    push_sent = False
    try:
        from app.services.push_service import send_to_user

        stats = await send_to_user(
            db,
            restaurant.owner_id,
            title,
            body,
            {
                "type": "low_stock",
                "menu_item_id": str(item.id),
                "restaurant_id": str(restaurant.id),
                "url": f"/web/restaurants/{restaurant.id}",
            },
            "amber",
        )
        push_sent = int((stats or {}).get("sent") or 0) > 0
    except Exception:
        logger.exception("No se pudo avisar del stock bajo de %s", item.id)
    if not push_sent:
        try:
            from app.services.email_service import send_low_stock_email

            owner = await db.get(User, restaurant.owner_id)
            if (
                owner
                and owner.is_active
                and not owner.is_guest
                and owner.email
                and not owner.email.lower().endswith("@guest.tupedidojr.com")
            ):
                base_url = (settings.APP_URL or "").rstrip("/")
                menu_url = f"{base_url}/web/restaurants/{restaurant.id}"
                await send_low_stock_email(
                    db,
                    owner.email,
                    owner.name or "",
                    restaurant.name,
                    item.name,
                    stock,
                    threshold,
                    menu_url,
                )
        except Exception:
            logger.exception("No se pudo enviar correo de stock bajo de %s", item.id)
    item.low_stock_alerted_at = now


async def reserve_for_order(
    db: AsyncSession,
    restaurant: Restaurant,
    items_data: list,
    order_id,
) -> None:
    """Descuenta existencias al crear el pedido. Lanza 409 si no alcanza."""
    if not restaurant.inventory_enabled:
        return
    from fastapi import HTTPException

    for entry in items_data:
        item = entry["menu_item"]
        quantity = int(entry["item"].quantity or 0)
        if quantity <= 0:
            continue
        if item.external_sku:
            continue  # BEKA controla su propia disponibilidad.
        locked = await db.scalar(
            select(MenuItem).where(MenuItem.id == item.id).with_for_update()
        )
        if not locked or locked.stock_quantity is None:
            continue
        if int(locked.stock_quantity) < quantity:
            raise HTTPException(
                status_code=409,
                detail=f"No hay suficiente existencia de {locked.name}",
            )
        locked.stock_quantity = int(locked.stock_quantity) - quantity
        if locked.stock_quantity <= 0:
            locked.stock_quantity = 0
            locked.is_available = False
            locked.availability_status = "out_of_stock"
        else:
            locked.availability_status = "in_stock"
        db.add(
            MenuItemStockMovement(
                menu_item_id=locked.id,
                order_id=order_id,
                delta=-quantity,
                reason="order",
            )
        )
        await _alert_low_stock(db, restaurant, locked)


async def restore_for_order(db: AsyncSession, order: Order) -> int:
    """Devuelve existencias de un pedido cancelado. Es idempotente."""
    movements = list(
        (
            await db.execute(
                select(MenuItemStockMovement).where(
                    MenuItemStockMovement.order_id == order.id,
                    MenuItemStockMovement.reason.in_(("order", "cancel")),
                )
            )
        )
        .scalars()
        .all()
    )
    if not movements:
        return 0
    if any(movement.reason == "cancel" for movement in movements):
        return 0
    restored = 0
    for movement in movements:
        if movement.delta >= 0:
            continue
        item = await db.scalar(
            select(MenuItem).where(MenuItem.id == movement.menu_item_id).with_for_update()
        )
        if not item:
            continue
        quantity = abs(int(movement.delta))
        item.stock_quantity = int(item.stock_quantity or 0) + quantity
        item.is_available = True
        item.availability_status = "in_stock"
        if item.stock_quantity > int(item.low_stock_threshold or 0):
            item.low_stock_alerted_at = None
        db.add(
            MenuItemStockMovement(
                menu_item_id=item.id,
                order_id=order.id,
                delta=quantity,
                reason="cancel",
                note="Stock restaurado por cancelación",
            )
        )
        restored += quantity
    return restored


async def adjust_stock(
    db: AsyncSession,
    item: MenuItem,
    new_quantity: int,
    note: str | None = None,
) -> MenuItem:
    from fastapi import HTTPException

    if new_quantity < 0:
        raise HTTPException(status_code=400, detail="La existencia no puede ser negativa")
    previous = int(item.stock_quantity or 0)
    item.stock_quantity = int(new_quantity)
    item.is_available = item.stock_quantity > 0
    item.availability_status = "in_stock" if item.is_available else "out_of_stock"
    if item.stock_quantity > int(item.low_stock_threshold or 0):
        item.low_stock_alerted_at = None
    delta = item.stock_quantity - previous
    if delta:
        db.add(
            MenuItemStockMovement(
                menu_item_id=item.id,
                delta=delta,
                reason="adjustment",
                note=(note or "").strip() or None,
            )
        )
    return item
