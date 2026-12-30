"""Reconstrucción de un pedido anterior usando el menú y precios actuales."""
from __future__ import annotations

from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import OrderStatus
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.restaurant import Restaurant
from app.services.order_service import (
    apply_commission,
    get_commission_rate,
    resolve_item_options,
)
from app.services.schedule_service import restaurant_open_state


def _money_value(value) -> float:
    return float(Decimal(str(value or 0)).quantize(Decimal("0.01")))


def _unavailable(name: str, reason: str) -> dict:
    return {"name": name or "Producto", "reason": reason}


async def build_reorder(
    db: AsyncSession, order: Order, user
) -> dict:
    if order.status != OrderStatus.DELIVERED.value:
        raise HTTPException(
            status_code=400,
            detail="Solo puedes repetir pedidos que ya fueron entregados.",
        )
    restaurant = await db.get(Restaurant, order.restaurant_id)
    if not restaurant or restaurant.status != "active":
        raise HTTPException(
            status_code=400,
            detail="Este negocio ya no está disponible por el momento.",
        )
    state = await restaurant_open_state(db, restaurant)
    if state.get("sales_paused"):
        raise HTTPException(status_code=400, detail=state["message"])
    if not restaurant.is_open:
        raise HTTPException(
            status_code=400,
            detail="El negocio no está recibiendo pedidos en este momento.",
        )
    if (
        state
        and (state.get("has_schedule") or state.get("closure_active"))
        and not state.get("is_open_now")
    ):
        message = state.get("message") or "El negocio está cerrado."
        raise HTTPException(
            status_code=400,
            detail=f"El negocio está cerrado. {message}",
        )

    order_items = list(order.items or [])
    menu_ids = [
        item.menu_item_id for item in order_items if item.menu_item_id
    ]
    menu_map: dict[str, MenuItem] = {}
    if menu_ids:
        rows = await db.execute(
            select(MenuItem).where(
                MenuItem.id.in_(menu_ids),
                MenuItem.restaurant_id == restaurant.id,
            )
        )
        menu_map = {str(item.id): item for item in rows.scalars().all()}

    rate = await get_commission_rate(db, restaurant)
    items: list[dict] = []
    unavailable: list[dict] = []

    for order_item in order_items:
        menu_item = (
            menu_map.get(str(order_item.menu_item_id))
            if order_item.menu_item_id
            else None
        )
        if not menu_item:
            unavailable.append(
                _unavailable(
                    order_item.name, "El producto ya no está en el menú"
                )
            )
            continue
        if (
            not menu_item.is_available
            or (
                menu_item.stock_quantity is not None
                and int(menu_item.stock_quantity) <= 0
            )
            or getattr(menu_item, "availability_status", "in_stock")
            == "out_of_stock"
        ):
            unavailable.append(
                _unavailable(
                    menu_item.name or order_item.name,
                    "Producto agotado o no disponible",
                )
            )
            continue

        available_options = {
            str(option.id)
            for group in (menu_item.option_groups or [])
            for option in (group.options or [])
            if option.is_available
        }
        selected_ids: list[str] = []
        removed_options: list[str] = []
        for chosen in order_item.options or []:
            option_id = str(chosen.option_id) if chosen.option_id else ""
            if option_id and option_id in available_options:
                if option_id not in selected_ids:
                    selected_ids.append(option_id)
            else:
                removed_options.append(chosen.name)

        try:
            unit_price, selected = await resolve_item_options(
                db, menu_item, selected_ids
            )
        except ValueError as exc:
            reason = (
                "Algunas opciones ya no están disponibles"
                if removed_options
                else str(exc)
            )
            unavailable.append(
                _unavailable(menu_item.name or order_item.name, reason)
            )
            continue

        try:
            quantity = max(1, min(int(order_item.quantity or 1), 99))
        except (TypeError, ValueError):
            quantity = 1
        display_price = (
            Decimal("0.00")
            if getattr(menu_item, "open_price", False)
            else apply_commission(unit_price, rate)
        )
        option_ids = [str(entry["option_id"]) for entry in selected]
        option_names = [
            f"{entry['group_name']}: {entry['name']}" for entry in selected
        ]
        items.append({
            "menu_item_id": str(menu_item.id),
            "name": menu_item.name,
            "price": _money_value(display_price),
            "base_price": _money_value(unit_price),
            "open_price": bool(getattr(menu_item, "open_price", False)),
            "price_note": getattr(menu_item, "price_note", None),
            "option_ids": option_ids,
            "option_names": option_names,
            "line_key": f"{menu_item.id}|{','.join(sorted(option_ids))}",
            "quantity": quantity,
            "restaurant_id": str(restaurant.id),
        })

    message = None
    if not items:
        message = "Ningún producto de este pedido está disponible por ahora."
    elif unavailable:
        message = (
            f"{len(unavailable)} producto(s) ya no están disponibles; "
            "puedes continuar con el resto."
        )
    return {
        "restaurant_id": str(restaurant.id),
        "restaurant_name": restaurant.name,
        "items": items,
        "unavailable_items": unavailable,
        "all_unavailable": not items,
        "message": message,
    }
