import asyncio
import json
import os
import uuid

from sqlalchemy import delete, select, update

from app.db.session import async_session
from app.models.chat_flags import ChatMute, ChatReport
from app.models.delivery_person import DeliveryPerson
from app.models.menu_category import MenuCategory
from app.models.menu_item import MenuItem
from app.models.order import Order
from app.models.order_chat_message import OrderChatMessage
from app.models.order_item import OrderItem
from app.models.restaurant import Restaurant
from app.models.restaurant_user import RestaurantUser
from app.models.user import User

SEED_PATH = os.environ.get("LOAD_SEED_PATH", "/tmp/carga_seed.json")


async def main() -> None:
    with open(SEED_PATH, encoding="utf-8") as handle:
        seed = json.load(handle)

    async with async_session() as db:
        user_ids = (
            await db.execute(
                select(User.id).where(User.email.like(f"{seed['prefix']}%"))
            )
        ).scalars().all()
        user_ids = list(user_ids)
        owner_id = uuid.UUID(seed["owner"]["id"])
        restaurant_ids = (
            await db.execute(
                select(Restaurant.id).where(Restaurant.owner_id == owner_id)
            )
        ).scalars().all()
        restaurant_ids = list(restaurant_ids)

        counts: dict[str, int] = {}
        order_ids = (
            await db.execute(
                select(Order.id).where(
                    (Order.restaurant_id.in_(restaurant_ids))
                    | (Order.user_id.in_(user_ids))
                )
            )
        ).scalars().all()
        chat_ids = (
            await db.execute(
                select(OrderChatMessage.id).where(
                    OrderChatMessage.order_id.in_(order_ids)
                )
            )
        ).scalars().all()

        async def run(label: str, statement) -> None:
            result = await db.execute(statement)
            counts[label] = int(result.rowcount or 0)

        if chat_ids:
            await run(
                "chat_reports",
                delete(ChatReport).where(ChatReport.message_id.in_(chat_ids)),
            )
        if order_ids:
            await run(
                "order_chats",
                delete(OrderChatMessage).where(OrderChatMessage.order_id.in_(order_ids)),
            )
        await run("chat_mutes", delete(ChatMute).where(ChatMute.user_id.in_(user_ids)))
        if order_ids:
            await run("order_items", delete(OrderItem).where(OrderItem.order_id.in_(order_ids)))
        await run(
            "delivery_current_order",
            update(DeliveryPerson)
            .where(DeliveryPerson.user_id.in_(user_ids))
            .values(current_order_id=None),
        )
        if order_ids:
            await run("orders", delete(Order).where(Order.id.in_(order_ids)))
        await run(
            "delivery_persons",
            delete(DeliveryPerson).where(DeliveryPerson.user_id.in_(user_ids)),
        )
        await run(
            "restaurant_users",
            delete(RestaurantUser).where(RestaurantUser.restaurant_id.in_(restaurant_ids)),
        )
        await run(
            "menu_items", delete(MenuItem).where(MenuItem.restaurant_id.in_(restaurant_ids))
        )
        await run(
            "menu_categories",
            delete(MenuCategory).where(MenuCategory.restaurant_id.in_(restaurant_ids)),
        )
        await run("restaurants", delete(Restaurant).where(Restaurant.id.in_(restaurant_ids)))
        await run("users", delete(User).where(User.id.in_(user_ids)))
        await db.commit()

    print(json.dumps({"run_id": seed["run_id"], "deleted": counts}, ensure_ascii=False))


asyncio.run(main())
