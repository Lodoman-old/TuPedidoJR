"""Ruta real por calles para repartidores (pedidos, multinegocio, envíos y mandados)."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.core.security import decode_access_token
from app.models.delivery_person import DeliveryPerson
from app.models.mandado import Mandado
from app.models.order import Order
from app.models.order_group import OrderGroup
from app.models.restaurant import Restaurant
from app.models.shipment import Shipment
from app.services import route_service


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client, name, email):
    resp = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert resp.status_code in (200, 201), resp.text
    token = resp.json()["access_token"]
    return token, uuid.UUID(decode_access_token(token)["sub"])


async def _setup(client, db_session):
    owner_token, owner_id = await _register(
        client, "Owner Ruta", "owner-ruta@test.com"
    )
    customer_token, customer_id = await _register(
        client, "Cliente Ruta", "cliente-ruta@test.com"
    )
    courier_token, courier_user_id = await _register(
        client, "Repartidor Ruta", "courier-ruta@test.com"
    )
    dp = DeliveryPerson(
        user_id=courier_user_id,
        vehicle_type="motorcycle",
        is_available=True,
        rating=4.5,
        total_deliveries=0,
        current_location="SRID=4326;POINT(-100.995 20.645)",
    )
    db_session.add(dp)
    await db_session.flush()
    restaurants = []
    for index, (lat, lng) in enumerate(
        ((20.645, -100.995), (20.650, -101.000))
    ):
        restaurant = Restaurant(
            id=uuid.uuid4(),
            name=f"Negocio Ruta {index + 1}",
            owner_id=owner_id,
            location=f"SRID=4326;POINT({lng} {lat})",
            address=f"Calle Negocio {index + 1}",
            is_open=True,
            status="active",
            delivery_mode="platform",
            delivery_enabled=True,
            affiliation_expires_at=date.today() + timedelta(days=365),
        )
        db_session.add(restaurant)
        restaurants.append(restaurant)
    await db_session.commit()
    return {
        "owner_token": owner_token,
        "customer_token": customer_token,
        "customer_id": customer_id,
        "courier_token": courier_token,
        "dp": dp,
        "restaurants": restaurants,
    }


async def test_single_order_route_before_and_after_pickup(client, db_session):
    data = await _setup(client, db_session)
    order = Order(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        restaurant_id=data["restaurants"][0].id,
        delivery_person_id=data["dp"].id,
        status="ready",
        delivery_mode="platform",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("125.00"),
        delivery_address="Calle Cliente 123",
        delivery_location="SRID=4326;POINT(-100.990 20.640)",
        payment_method="cash",
        payment_status="pending",
    )
    db_session.add(order)
    await db_session.commit()
    resp = await client.get(
        f"/api/v1/delivery/orders/{order.id}/route",
        params={"lat": 20.644, "lng": -100.994},
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["mode"] == "order"
    assert payload["origin"]["lat"] == 20.644
    assert [stop["type"] for stop in payload["stops"]] == ["pickup", "delivery"]
    assert len(payload["geometry"]) >= 3
    assert payload["distance_km"] >= 0

    order.status = "picked_up"
    await db_session.commit()
    picked = await client.get(
        f"/api/v1/delivery/orders/{order.id}/route",
        params={"lat": 20.641, "lng": -100.991},
        headers=_headers(data["courier_token"]),
    )
    assert picked.status_code == 200, picked.text
    stops = picked.json()["stops"]
    assert [stop["type"] for stop in stops] == ["delivery"]


async def test_group_route_orders_pickups_nearest_first(
    client, db_session
):
    data = await _setup(client, db_session)
    group = OrderGroup(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        status="preparing",
        delivery_address="Calle Cliente 123",
        delivery_location="SRID=4326;POINT(-100.990 20.640)",
        total=Decimal("200.00"),
        payment_method="cash",
        payment_status="pending",
    )
    db_session.add(group)
    await db_session.flush()
    orders = []
    for index, restaurant in enumerate(data["restaurants"]):
        order = Order(
            id=uuid.uuid4(),
            user_id=data["customer_id"],
            restaurant_id=restaurant.id,
            parent_order_id=group.id,
            delivery_person_id=data["dp"].id,
            status="ready",
            delivery_mode="platform",
            subtotal=Decimal("75.00"),
            delivery_fee=Decimal("25.00") if index == 0 else Decimal("10.00"),
            total=Decimal("100.00"),
            delivery_address="Calle Cliente 123",
            delivery_location="SRID=4326;POINT(-100.990 20.640)",
            payment_method="cash",
            payment_status="pending",
        )
        db_session.add(order)
        orders.append(order)
    await db_session.commit()
    # El repartidor está más cerca del negocio 2.
    resp = await client.get(
        f"/api/v1/delivery/groups/{group.id}/route",
        params={"lat": 20.650, "lng": -101.000},
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["mode"] == "group"
    assert payload["group_id"] == str(group.id)
    stops = payload["stops"]
    assert [stop["type"] for stop in stops] == ["pickup", "pickup", "delivery"]
    assert stops[0]["name"] == "Negocio Ruta 2"
    assert stops[1]["name"] == "Negocio Ruta 1"
    assert stops[2]["type"] == "delivery"
    assert [stop["sequence"] for stop in stops] == [1, 2, 3]
    assert len(payload["geometry"]) >= 4

    other_token, other_id = await _register(
        client, "Otro Ruta", "otro-ruta@test.com"
    )
    db_session.add(
        DeliveryPerson(
            user_id=other_id,
            vehicle_type="bicycle",
            is_available=True,
            rating=4.5,
            total_deliveries=0,
        )
    )
    await db_session.commit()
    denied = await client.get(
        f"/api/v1/delivery/groups/{group.id}/route",
        headers=_headers(other_token),
    )
    assert denied.status_code == 403


async def test_shipment_route_before_and_after_pickup(client, db_session):
    data = await _setup(client, db_session)
    shipment = Shipment(
        id=uuid.uuid4(),
        store_id=data["restaurants"][0].id,
        created_by_id=data["customer_id"],
        delivery_person_id=data["dp"].id,
        status="accepted",
        recipient_name="Ana López",
        recipient_phone="4121234567",
        delivery_address="Calle Cliente 123",
        delivery_location="SRID=4326;POINT(-100.990 20.640)",
        package_description="Paquete de ropa",
    )
    db_session.add(shipment)
    await db_session.commit()
    resp = await client.get(
        f"/api/v1/delivery/shipments/{shipment.id}/route",
        params={"lat": 20.644, "lng": -100.994},
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["mode"] == "shipment"
    assert payload["title"].startswith("Envío ENV-")
    assert [stop["type"] for stop in payload["stops"]] == ["pickup", "delivery"]
    assert payload["stops"][0]["name"] == "Negocio Ruta 1"
    assert "Ana López" in payload["stops"][1]["name"]
    assert len(payload["geometry"]) >= 3

    other_token, other_id = await _register(
        client, "Otro Ruta Envío", "otro-ruta-envio@test.com"
    )
    db_session.add(
        DeliveryPerson(
            user_id=other_id,
            vehicle_type="bicycle",
            is_available=True,
            rating=4.5,
            total_deliveries=0,
        )
    )
    await db_session.commit()
    denied = await client.get(
        f"/api/v1/delivery/shipments/{shipment.id}/route",
        headers=_headers(other_token),
    )
    assert denied.status_code == 403

    shipment.status = "picked_up"
    await db_session.commit()
    picked = await client.get(
        f"/api/v1/delivery/shipments/{shipment.id}/route",
        params={"lat": 20.641, "lng": -100.991},
        headers=_headers(data["courier_token"]),
    )
    assert picked.status_code == 200, picked.text
    assert [stop["type"] for stop in picked.json()["stops"]] == ["delivery"]

    shipment.status = "delivered"
    await db_session.commit()
    closed = await client.get(
        f"/api/v1/delivery/shipments/{shipment.id}/route",
        headers=_headers(data["courier_token"]),
    )
    assert closed.status_code == 400


async def test_mandado_route_before_and_after_purchase(client, db_session):
    data = await _setup(client, db_session)
    mandado = Mandado(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        delivery_person_id=data["dp"].id,
        description="Comprar medicina",
        estimated_budget=Decimal("100.00"),
        delivery_fee=Decimal("20.00"),
        delivery_fee_estimated=Decimal("20.00"),
        estimated_total=Decimal("130.00"),
        status="accepted",
        pickup_address="Farmacia Centro",
        pickup_location="SRID=4326;POINT(-100.995 20.645)",
        pickup_confirmed_at=datetime.now(timezone.utc),
        delivery_address="Calle Cliente 123",
        delivery_location="SRID=4326;POINT(-100.990 20.640)",
    )
    db_session.add(mandado)
    await db_session.commit()
    resp = await client.get(
        f"/api/v1/delivery/mandados/{mandado.id}/route",
        params={"lat": 20.644, "lng": -100.994},
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["mode"] == "mandado"
    assert payload["title"].startswith("Mandado #")
    assert [stop["type"] for stop in payload["stops"]] == ["pickup", "delivery"]
    assert payload["stops"][0]["name"] == "Farmacia Centro"
    assert len(payload["geometry"]) >= 3

    other_token, other_id = await _register(
        client, "Otro Ruta Mandado", "otro-ruta-mandado@test.com"
    )
    db_session.add(
        DeliveryPerson(
            user_id=other_id,
            vehicle_type="bicycle",
            is_available=True,
            rating=4.5,
            total_deliveries=0,
        )
    )
    await db_session.commit()
    denied = await client.get(
        f"/api/v1/delivery/mandados/{mandado.id}/route",
        headers=_headers(other_token),
    )
    assert denied.status_code == 403

    mandado.status = "purchased"
    await db_session.commit()
    after_purchase = await client.get(
        f"/api/v1/delivery/mandados/{mandado.id}/route",
        params={"lat": 20.641, "lng": -100.991},
        headers=_headers(data["courier_token"]),
    )
    assert after_purchase.status_code == 200, after_purchase.text
    assert [stop["type"] for stop in after_purchase.json()["stops"]] == [
        "delivery"
    ]

    mandado.status = "completed"
    await db_session.commit()
    closed = await client.get(
        f"/api/v1/delivery/mandados/{mandado.id}/route",
        headers=_headers(data["courier_token"]),
    )
    assert closed.status_code == 400


async def test_mandado_route_requires_confirmed_pickup(client, db_session):
    data = await _setup(client, db_session)
    mandado = Mandado(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        delivery_person_id=data["dp"].id,
        description="Comprar pan",
        estimated_budget=Decimal("50.00"),
        delivery_fee=Decimal("20.00"),
        delivery_fee_estimated=Decimal("20.00"),
        estimated_total=Decimal("80.00"),
        status="accepted",
        delivery_address="Calle Cliente 123",
        delivery_location="SRID=4326;POINT(-100.990 20.640)",
    )
    db_session.add(mandado)
    await db_session.commit()
    resp = await client.get(
        f"/api/v1/delivery/mandados/{mandado.id}/route",
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 400
    assert "confirma la tienda" in resp.json()["detail"].lower()


async def test_route_geometry_uses_osrm_geojson(client, db_session, monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {
                "routes": [{
                    "distance": 1900.0,
                    "duration": 240.0,
                    "geometry": {
                        "coordinates": [
                            [-100.995, 20.645],
                            [-100.992, 20.642],
                            [-100.990, 20.640],
                        ]
                    },
                }]
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None):
            captured["url"] = url
            captured["params"] = params
            return FakeResponse()

    from app.services.setting_service import set_setting

    await set_setting(db_session, "OSRM_URL", "http://osrm.test")
    route_service.clear_route_cache()
    monkeypatch.setattr(route_service.httpx, "AsyncClient", FakeClient)
    result = await route_service.route_geometry(
        db_session, [(20.645, -100.995), (20.640, -100.990)]
    )
    assert result["source"] == "osrm"
    assert result["distance_km"] == 1.9
    assert result["duration_min"] == 4.0
    assert result["coordinates"][0] == [20.645, -100.995]
    assert result["coordinates"][-1] == [20.640, -100.990]
    assert captured["params"]["overview"] == "full"
    assert captured["params"]["geometries"] == "geojson"


async def test_grouped_route_combines_orders_shipments_and_mandados(
    client, db_session
):
    from app.models.order_group import OrderGroup

    data = await _setup(client, db_session)
    order_ready = Order(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        restaurant_id=data["restaurants"][0].id,
        delivery_person_id=data["dp"].id,
        status="ready",
        delivery_mode="platform",
        subtotal=Decimal("100.00"),
        delivery_fee=Decimal("25.00"),
        total=Decimal("125.00"),
        delivery_address="Calle Cliente 10",
        delivery_location="SRID=4326;POINT(-100.988 20.638)",
        payment_method="cash",
        payment_status="pending",
    )
    order_picked = Order(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        restaurant_id=data["restaurants"][1].id,
        delivery_person_id=data["dp"].id,
        status="picked_up",
        delivery_mode="platform",
        subtotal=Decimal("80.00"),
        delivery_fee=Decimal("20.00"),
        total=Decimal("100.00"),
        delivery_address="Calle Cliente 20",
        delivery_location="SRID=4326;POINT(-100.980 20.636)",
        payment_method="cash",
        payment_status="pending",
    )
    group = OrderGroup(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        status="preparing",
        delivery_address="Calle Grupo 30",
        delivery_location="SRID=4326;POINT(-100.986 20.634)",
        total=Decimal("200.00"),
        payment_method="cash",
        payment_status="pending",
    )
    db_session.add_all([order_ready, order_picked, group])
    await db_session.flush()
    group_orders = []
    for index, restaurant in enumerate(data["restaurants"]):
        child = Order(
            id=uuid.uuid4(),
            user_id=data["customer_id"],
            restaurant_id=restaurant.id,
            parent_order_id=group.id,
            delivery_person_id=data["dp"].id,
            status="ready",
            delivery_mode="platform",
            subtotal=Decimal("75.00"),
            delivery_fee=Decimal("25.00") if index == 0 else Decimal("10.00"),
            total=Decimal("100.00"),
            delivery_address="Calle Grupo 30",
            delivery_location="SRID=4326;POINT(-100.986 20.634)",
            payment_method="cash",
            payment_status="pending",
        )
        db_session.add(child)
        group_orders.append(child)
    shipment = Shipment(
        id=uuid.uuid4(),
        store_id=data["restaurants"][1].id,
        created_by_id=data["customer_id"],
        delivery_person_id=data["dp"].id,
        status="accepted",
        recipient_name="Laura Envío",
        recipient_phone="4120000000",
        delivery_address="Calle Envío 40",
        delivery_location="SRID=4326;POINT(-100.978 20.632)",
        package_description="Ropa",
    )
    mandado = Mandado(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        delivery_person_id=data["dp"].id,
        description="Comprar medicina",
        estimated_budget=Decimal("100.00"),
        delivery_fee=Decimal("20.00"),
        delivery_fee_estimated=Decimal("20.00"),
        estimated_total=Decimal("130.00"),
        status="accepted",
        pickup_address="Farmacia Centro",
        pickup_location="SRID=4326;POINT(-100.992 20.643)",
        pickup_confirmed_at=datetime.now(timezone.utc),
        delivery_address="Calle Mandado 50",
        delivery_location="SRID=4326;POINT(-100.976 20.630)",
    )
    unconfirmed = Mandado(
        id=uuid.uuid4(),
        user_id=data["customer_id"],
        delivery_person_id=data["dp"].id,
        description="Comprar pan",
        estimated_budget=Decimal("50.00"),
        delivery_fee=Decimal("20.00"),
        delivery_fee_estimated=Decimal("20.00"),
        estimated_total=Decimal("80.00"),
        status="accepted",
        delivery_address="Calle Pan 60",
        delivery_location="SRID=4326;POINT(-100.974 20.628)",
    )
    db_session.add_all([shipment, mandado, unconfirmed])
    await db_session.commit()

    resp = await client.get(
        "/api/v1/delivery/route/grouped",
        params={"lat": 20.644, "lng": -100.994},
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["mode"] == "grouped"
    assert payload["title"].startswith("Ruta agrupada")
    assert payload["service_count"] == 5
    stops = payload["stops"]
    assert [stop["sequence"] for stop in stops] == list(
        range(1, len(stops) + 1)
    )
    # Recogida de pedido, entrega de pedido, grupo, envío y mandado confirmado.
    assert len(stops) == 10
    order_pickup_index = next(
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "order"
        and stop["type"] == "pickup"
        and stop["order_id"] == str(order_ready.id)
    )
    order_delivery_index = next(
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "order"
        and stop["type"] == "delivery"
        and stop["order_id"] == str(order_ready.id)
    )
    assert order_pickup_index < order_delivery_index
    picked_delivery = next(
        stop for stop in stops
        if stop["service_type"] == "order"
        and stop["type"] == "delivery"
        and stop["order_id"] == str(order_picked.id)
    )
    assert picked_delivery["label"] == "Entregar pedido"
    assert not any(
        stop["order_id"] == str(order_picked.id) and stop["type"] == "pickup"
        for stop in stops
    )
    group_pickups = [
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "group" and stop["type"] == "pickup"
    ]
    group_delivery = next(
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "group" and stop["type"] == "delivery"
    )
    assert len(group_pickups) == 2
    assert all(index < group_delivery for index in group_pickups)
    assert "pedido múltiple" in stops[group_delivery]["label"].lower()
    shipment_pickup = next(
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "shipment" and stop["type"] == "pickup"
    )
    shipment_delivery = next(
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "shipment" and stop["type"] == "delivery"
    )
    assert shipment_pickup < shipment_delivery
    assert "Laura Envío" in stops[shipment_delivery]["name"]
    mandado_pickup = next(
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "mandado" and stop["type"] == "pickup"
    )
    mandado_delivery = next(
        i for i, stop in enumerate(stops)
        if stop["service_type"] == "mandado" and stop["type"] == "delivery"
    )
    assert mandado_pickup < mandado_delivery
    assert stops[mandado_pickup]["name"] == "Farmacia Centro"
    assert not any(stop["order_id"] == str(unconfirmed.id) for stop in stops)
    assert any("confirma la tienda" in w.lower() for w in payload["warnings"])
    assert all("_requires" not in stop and "_provides" not in stop for stop in stops)
    assert len(payload["geometry"]) >= 3


async def test_grouped_route_requires_active_services(client, db_session):
    data = await _setup(client, db_session)
    resp = await client.get(
        "/api/v1/delivery/route/grouped",
        headers=_headers(data["courier_token"]),
    )
    assert resp.status_code == 400
    assert "servicios activos" in resp.json()["detail"].lower()


def test_optimized_sequence_respects_pickup_before_delivery():
    from app.services.delivery_route_service import _optimized_sequence

    origin = {"lat": 20.640, "lng": -100.990}
    stops = [
        {
            "id": "b_del",
            "lat": 20.635,
            "lng": -100.985,
            "_requires": ["bp"],
            "_provides": ["bd"],
        },
        {
            "id": "b_pick",
            "lat": 20.632,
            "lng": -100.982,
            "_requires": [],
            "_provides": ["bp"],
        },
        {
            "id": "a_del",
            "lat": 20.641,
            "lng": -100.989,
            "_requires": ["ap"],
            "_provides": ["ad"],
        },
        {
            "id": "a_pick",
            "lat": 20.6405,
            "lng": -100.9905,
            "_requires": [],
            "_provides": ["ap"],
        },
    ]
    ordered = [stop["id"] for stop in _optimized_sequence(stops, origin)]
    assert ordered == ["a_pick", "a_del", "b_pick", "b_del"]
