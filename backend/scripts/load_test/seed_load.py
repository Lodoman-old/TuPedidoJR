import asyncio
import json
import os
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.core.security import hash_password
from app.db.session import async_session
from app.models.delivery_person import DeliveryPerson
from app.models.menu_item import MenuItem
from app.models.restaurant import Restaurant
from app.models.restaurant_user import RestaurantUser
from app.models.user import User

PASSWORD = "Carga1234"
RUN_ID = os.environ.get("RUN_ID") or datetime.now().strftime("%m%d%H%M%S")
BUSINESSES = int(os.environ.get("LOAD_BUSINESSES", "6"))
CUSTOMERS = int(os.environ.get("LOAD_CUSTOMERS", "30"))
COURIERS = int(os.environ.get("LOAD_COURIERS", "8"))
PREFIX = f"carga.{RUN_ID}."
OUT = os.environ.get("LOAD_SEED_OUT", "/tmp/carga_seed.json")


def email(local: str) -> str:
    return f"{PREFIX}{local}@tupedidojr.com"


async def main() -> None:
    data = {
        "run_id": RUN_ID,
        "password": PASSWORD,
        "prefix": PREFIX,
        "owner": None,
        "admin": None,
        "customers": [],
        "couriers": [],
        "businesses": [],
    }
    async with async_session() as db:
        owner = User(
            name=f"Prueba Carga Dueño {RUN_ID}",
            email=email("dueno"),
            phone="4129000001",
            password_hash=hash_password(PASSWORD),
            referral_code=f"C{RUN_ID[-6:]}D",
            is_active=True,
            email_verified=True,
        )
        admin = User(
            name=f"Prueba Carga Admin {RUN_ID}",
            email=email("admin"),
            phone="4129000002",
            password_hash=hash_password(PASSWORD),
            referral_code=f"C{RUN_ID[-6:]}A",
            is_active=True,
            email_verified=True,
            is_superuser=True,
        )
        db.add_all([owner, admin])
        await db.flush()
        data["owner"] = {"email": owner.email, "id": str(owner.id)}
        data["admin"] = {"email": admin.email, "id": str(admin.id)}

        customers = []
        for index in range(CUSTOMERS):
            user = User(
                name=f"Cliente Carga {RUN_ID} {index + 1:02d}",
                email=email(f"cliente{index + 1:02d}"),
                phone=f"4128{index + 1:06d}",
                password_hash=hash_password(PASSWORD),
                referral_code=f"C{RUN_ID[-4:]}{index + 1:02d}",
                is_active=True,
                email_verified=True,
            )
            customers.append(user)
            data["customers"].append({"email": user.email, "id": str(user.id)})
        db.add_all(customers)

        couriers = []
        for index in range(COURIERS):
            user = User(
                name=f"Repartidor Carga {RUN_ID} {index + 1:02d}",
                email=email(f"repartidor{index + 1:02d}"),
                phone=f"4127{index + 1:06d}",
                password_hash=hash_password(PASSWORD),
                referral_code=f"R{RUN_ID[-4:]}{index + 1:02d}",
                is_active=True,
                email_verified=True,
            )
            couriers.append(user)
            data["couriers"].append({"email": user.email, "id": str(user.id)})
        db.add_all(couriers)
        await db.flush()

        for index, user in enumerate(couriers):
            lat = 20.6400 + (index % 3) * 0.0005
            lng = -100.9900 + (index // 3) * 0.0005
            db.add(
                DeliveryPerson(
                    user_id=user.id,
                    vehicle_type="motorcycle",
                    is_available=True,
                    current_location=f"SRID=4326;POINT({lng} {lat})",
                    rating=Decimal("4.8"),
                    total_deliveries=0,
                    is_mandadero=False,
                )
            )

        for b_index in range(BUSINESSES):
            lat = 20.6400 + (b_index % 10) * 0.0008
            lng = -100.9900 - (b_index // 10) * 0.0008
            restaurant = Restaurant(
                owner_id=owner.id,
                name=f"PRUEBA CARGA {RUN_ID} {b_index + 1:02d}",
                slug=f"prueba-carga-{RUN_ID.lower()}-{b_index + 1}",
                address=f"Calle de prueba {100 + b_index}, Centro",
                neighborhood="Centro",
                phone="4129000100",
                location=f"SRID=4326;POINT({lng} {lat})",
                business_type="restaurant",
                status="active",
                is_open=True,
                public_page_enabled=False,
                show_address=False,
                delivery_mode="platform",
                delivery_enabled=True,
                pickup_enabled=True,
                catalog_enabled=True,
                accepts_custom_requests=False,
                delivery_radius_m=6000,
                delivery_fee=Decimal("15.00"),
                affiliation_expires_at=date.today() + timedelta(days=365),
                affiliation_plan_months=12,
            )
            db.add(restaurant)
            await db.flush()
            db.add(
                RestaurantUser(
                    restaurant_id=restaurant.id,
                    user_id=owner.id,
                    role="owner",
                    is_active=True,
                )
            )
            items = []
            for item_index, price in enumerate(("50.00", "80.00", "120.00")):
                item = MenuItem(
                    restaurant_id=restaurant.id,
                    name=f"Producto {item_index + 1} {RUN_ID}",
                    price=Decimal(price),
                    preparation_time_min=3 + item_index * 2,
                    is_available=True,
                )
                db.add(item)
                items.append(item)
            await db.flush()
            data["businesses"].append(
                {
                    "id": str(restaurant.id),
                    "name": restaurant.name,
                    "lat": lat,
                    "lng": lng,
                    "items": [{"id": str(item.id), "price": str(item.price)} for item in items],
                }
            )

        await db.commit()

    with open(OUT, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    print("SEED_OK", OUT, RUN_ID)


asyncio.run(main())
