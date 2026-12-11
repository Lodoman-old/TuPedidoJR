import asyncio
import json
import os
import random
import statistics
import time
from collections import Counter

import httpx

BASE = os.environ.get("LOAD_BASE_URL", "http://127.0.0.1:8000")
SEED_PATH = os.environ.get("LOAD_SEED_PATH", "/carga_seed.json")
DURATION_READ = int(os.environ.get("LOAD_READ_SECONDS", "30"))
ORDERS = int(os.environ.get("LOAD_ORDERS", "120"))
READY_ORDERS = int(os.environ.get("LOAD_READY_ORDERS", "80"))
ACCEPTS = int(os.environ.get("LOAD_ACCEPTS", "40"))
PICKUPS = int(os.environ.get("LOAD_PICKUPS", "20"))
DELIVERS = int(os.environ.get("LOAD_DELIVERS", "10"))
CHAT_ORDERS = int(os.environ.get("LOAD_CHAT_ORDERS", "40"))
READ_WORKERS = int(os.environ.get("LOAD_READ_WORKERS", "20"))


class Stats:
    def __init__(self, name: str) -> None:
        self.name = name
        self.latencies: list[float] = []
        self.status: Counter = Counter()
        self.errors: list[str] = []

    def add(self, ms: float, status: int, error: str | None = None) -> None:
        self.latencies.append(ms)
        self.status[str(status)] += 1
        if error and len(self.errors) < 10:
            self.errors.append(error)

    def summary(self) -> dict:
        if not self.latencies:
            return {"count": 0}
        ordered = sorted(self.latencies)
        def pct(p: float) -> float:
            index = min(len(ordered) - 1, int(round((p / 100) * (len(ordered) - 1))))
            return round(ordered[index], 2)
        return {
            "count": len(ordered),
            "ok": sum(count for code, count in self.status.items() if code in ("200", "201", "204")),
            "status": dict(self.status),
            "p50_ms": pct(50),
            "p95_ms": pct(95),
            "p99_ms": pct(99),
            "max_ms": round(ordered[-1], 2),
            "mean_ms": round(statistics.fmean(ordered), 2),
            "errors": self.errors,
        }


async def main() -> None:
    with open(SEED_PATH, encoding="utf-8") as handle:
        seed = json.load(handle)

    password = seed["password"]
    businesses = seed["businesses"]
    customers = seed["customers"]
    couriers = seed["couriers"]
    owner_email = seed["owner"]["email"]
    admin_email = seed["admin"]["email"]

    phases: dict[str, Stats] = {}
    client = httpx.AsyncClient(
        base_url=BASE,
        timeout=httpx.Timeout(60.0),
        limits=httpx.Limits(max_connections=120, max_keepalive_connections=60),
    )

    def headers(token: str | None) -> dict:
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def call(
        stats: Stats,
        method: str,
        path: str,
        token: str | None = None,
        payload: dict | None = None,
        expect: tuple[int, ...] = (200, 201, 204),
    ) -> httpx.Response | None:
        started = time.perf_counter()
        try:
            response = await client.request(
                method, path, headers=headers(token), json=payload
            )
            elapsed = (time.perf_counter() - started) * 1000
            ok = response.status_code in expect
            stats.add(
                elapsed,
                response.status_code,
                None if ok else f"{method} {path} -> {response.status_code}: {response.text[:180]}",
            )
            return response
        except Exception as exc:  # noqa: BLE001
            elapsed = (time.perf_counter() - started) * 1000
            stats.add(elapsed, 0, f"{method} {path}: {exc!r}"[:200])
            return None

    async def login(email: str) -> str | None:
        stats = phases.setdefault("login", Stats("login"))
        response = await call(
            stats,
            "POST",
            "/api/v1/auth/login",
            payload={"email": email, "password": password},
        )
        if not response or response.status_code != 200:
            return None
        return response.json().get("access_token")

    # 1. Login
    started_all = time.perf_counter()
    all_emails = [owner_email, admin_email] + [row["email"] for row in customers] + [
        row["email"] for row in couriers
    ]
    tokens = await asyncio.gather(*(login(email) for email in all_emails))
    owner_token = tokens[0]
    admin_token = tokens[1]
    customer_tokens = tokens[2 : 2 + len(customers)]
    courier_tokens = tokens[2 + len(customers) :]

    if not owner_token:
        print(json.dumps({"fatal": "No se pudo iniciar sesión el dueño de prueba"}))
        return

    # 2. Create orders
    order_stats = phases.setdefault("create_orders", Stats("create_orders"))
    sem_orders = asyncio.Semaphore(15)
    created_orders: list[dict] = []

    async def create_order(index: int) -> None:
        business = businesses[index % len(businesses)]
        item = random.choice(business["items"])
        customer_index = index % len(customers)
        token = customer_tokens[customer_index]
        if not token:
            return
        payload = {
            "restaurant_id": business["id"],
            "items": [{"menu_item_id": item["id"], "quantity": 1}],
            "delivery_address": "Calle de prueba 123, Centro",
            "delivery_location": {
                "lat": business["lat"] + random.uniform(-0.001, 0.001),
                "lng": business["lng"] + random.uniform(-0.001, 0.001),
            },
            "payment_method": "cash",
        }
        async with sem_orders:
            response = await call(
                order_stats, "POST", "/api/v1/orders", token=token, payload=payload
            )
        if response and response.status_code == 201:
            body = response.json()
            created_orders.append(
                {
                    "id": body["id"],
                    "customer_index": customer_index,
                    "customer_token": token,
                    "business_index": index % len(businesses),
                    "business_id": business["id"],
                }
            )

    await asyncio.gather(*(create_order(i) for i in range(ORDERS)))

    # 3. Business marks orders ready
    ready_stats = phases.setdefault("mark_ready", Stats("mark_ready"))
    sem_ready = asyncio.Semaphore(12)
    ready_orders = created_orders[:READY_ORDERS]

    async def mark_ready(order: dict) -> None:
        async with sem_ready:
            await call(
                ready_stats,
                "PATCH",
                f"/api/v1/orders/{order['id']}/status",
                token=owner_token,
                payload={"status": "ready"},
            )

    await asyncio.gather(*(mark_ready(order) for order in ready_orders))

    # 4. Couriers update location and accept orders
    location_stats = phases.setdefault("courier_location", Stats("courier_location"))
    for token in courier_tokens:
        if token:
            await call(
                location_stats,
                "PATCH",
                "/api/v1/delivery/location",
                token=token,
                payload={"lat": 20.64, "lng": -100.99},
            )

    available_stats = phases.setdefault("courier_available", Stats("courier_available"))
    accept_stats = phases.setdefault("courier_accept", Stats("courier_accept"))
    sem_courier = asyncio.Semaphore(8)
    available: list[str] = []
    for token in courier_tokens:
        if not token:
            continue
        response = await call(
            available_stats, "GET", "/api/v1/delivery/available-orders", token=token
        )
        if response and response.status_code == 200:
            available.extend(row["id"] for row in response.json())
    available = list(dict.fromkeys(available))

    async def accept(order_id: str, token: str) -> None:
        async with sem_courier:
            await call(
                accept_stats,
                "POST",
                f"/api/v1/delivery/accept/{order_id}",
                token=token,
            )

    for index, order_id in enumerate(available[:ACCEPTS]):
        token = courier_tokens[index % len(courier_tokens)]
        if token:
            await accept(order_id, token)

    # 5. Map assigned orders to the courier that owns them
    mine_stats = phases.setdefault("courier_mine", Stats("courier_mine"))
    assignments: dict[str, str] = {}
    for token in courier_tokens:
        if not token:
            continue
        response = await call(
            mine_stats, "GET", "/api/v1/delivery/orders", token=token
        )
        if response and response.status_code == 200:
            for row in response.json():
                if row.get("delivery_person_id"):
                    assignments[row["id"]] = token

    # 6. Pickup and deliver a subset
    pickup_stats = phases.setdefault("courier_pickup", Stats("courier_pickup"))
    deliver_stats = phases.setdefault("courier_deliver", Stats("courier_deliver"))
    assigned_ids = list(assignments.keys())
    picked: list[str] = []
    for order_id in assigned_ids[:PICKUPS]:
        response = await call(
            pickup_stats,
            "POST",
            f"/api/v1/delivery/pickup/{order_id}",
            token=assignments[order_id],
        )
        if response and response.status_code in (200, 201):
            picked.append(order_id)
    for order_id in picked[:DELIVERS]:
        await call(
            deliver_stats,
            "POST",
            f"/api/v1/delivery/deliver/{order_id}",
            token=assignments[order_id],
        )

    # 7. Chat traffic
    chat_stats = phases.setdefault("chat_messages", Stats("chat_messages"))
    chat_read_stats = phases.setdefault("chat_threads", Stats("chat_threads"))
    sem_chat = asyncio.Semaphore(10)
    chat_orders = created_orders[:CHAT_ORDERS]

    async def chat_flow(order: dict) -> None:
        async with sem_chat:
            customer_token = order["customer_token"]
            order_id = order["id"]
            await call(
                chat_stats,
                "POST",
                f"/api/v1/chat/orders/{order_id}/business",
                token=customer_token,
                payload={"body": "Mensaje de prueba de carga"},
            )
            await call(
                chat_stats,
                "POST",
                f"/api/v1/chat/orders/{order_id}/business",
                token=owner_token,
                payload={"body": "Respuesta del negocio de prueba"},
            )
            await call(
                chat_read_stats,
                "GET",
                f"/api/v1/chat/orders/{order_id}/business",
                token=owner_token,
            )
            courier_token = assignments.get(order_id)
            if courier_token:
                await call(
                    chat_stats,
                    "POST",
                    f"/api/v1/chat/orders/{order_id}/courier",
                    token=customer_token,
                    payload={"body": "Mensaje al repartidor de prueba"},
                )
                await call(
                    chat_stats,
                    "POST",
                    f"/api/v1/chat/orders/{order_id}/courier",
                    token=courier_token,
                    payload={"body": "Respuesta del repartidor de prueba"},
                )
                await call(
                    chat_stats,
                    "POST",
                    f"/api/v1/chat/orders/{order_id}/business_courier",
                    token=owner_token,
                    payload={"body": "Coordinación negocio repartidor"},
                )
                await call(
                    chat_stats,
                    "POST",
                    f"/api/v1/chat/orders/{order_id}/business_courier",
                    token=courier_token,
                    payload={"body": "Confirmado por el repartidor"},
                )

    await asyncio.gather(*(chat_flow(order) for order in chat_orders))

    # 8. Read stress
    read_stats = phases.setdefault("read_stress", Stats("read_stress"))
    deadline = time.perf_counter() + DURATION_READ

    async def read_worker() -> None:
        while time.perf_counter() < deadline:
            scenario = random.randrange(7)
            if scenario == 0:
                await call(read_stats, "GET", "/api/v1/restaurants?limit=20")
            elif scenario == 1 and customer_tokens:
                token = random.choice(customer_tokens)
                if token:
                    await call(read_stats, "GET", "/api/v1/orders", token=token)
            elif scenario == 2 and customer_tokens:
                token = random.choice(customer_tokens)
                if token:
                    await call(read_stats, "GET", "/api/v1/chat/unread", token=token)
            elif scenario == 3 and businesses:
                business = random.choice(businesses)
                await call(
                    read_stats,
                    "GET",
                    f"/api/v1/restaurants/{business['id']}/orders",
                    token=owner_token,
                )
            elif scenario == 4:
                await call(read_stats, "GET", "/api/v1/restaurants/mine", token=owner_token)
            elif scenario == 5 and courier_tokens:
                token = random.choice(courier_tokens)
                if token:
                    await call(
                        read_stats,
                        "GET",
                        "/api/v1/delivery/available-orders",
                        token=token,
                    )
            elif scenario == 6:
                await call(
                    read_stats, "GET", "/api/v1/admin/delivery/monitor", token=admin_token
                )

    await asyncio.gather(*(read_worker() for _ in range(READ_WORKERS)))

    await client.aclose()

    result = {
        "run_id": seed["run_id"],
        "duration_seconds": round(time.perf_counter() - started_all, 2),
        "orders_created": len(created_orders),
        "couriers": len(couriers),
        "customers": len(customers),
        "businesses": len(businesses),
        "available_orders_seen": len(available),
        "assigned_orders_seen": len(assignments),
        "picked_orders": len(picked),
        "phases": {name: stats.summary() for name, stats in phases.items()},
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


asyncio.run(main())
