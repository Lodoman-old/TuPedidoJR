"""Alta y listado de varios negocios independientes para un mismo dueño."""
from httpx import AsyncClient


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, email: str, name: str) -> str:
    response = await client.post(
        "/api/v1/auth/register",
        json={"name": name, "email": email, "password": "pass1234"},
    )
    assert response.status_code == 201, response.text
    return response.json()["access_token"]


def _business(name: str, business_type: str = "restaurant") -> dict:
    return {
        "name": name,
        "business_type": business_type,
        "address": "Calle de prueba 123, Centro",
        "phone": "5550000000",
        "neighborhood": "Centro",
        "lat": 20.644,
        "lng": -100.993,
    }


async def test_owner_can_create_and_list_independent_businesses(client):
    token = await _register(client, "multi-owner@test.com", "Dueño Multi")

    empty = await client.get("/api/v1/restaurants/mine", headers=_headers(token))
    assert empty.status_code == 200
    assert empty.json() == []

    first = await client.post(
        "/api/v1/restaurants/mine",
        headers=_headers(token),
        json=_business("Taquería Centro"),
    )
    assert first.status_code == 201, first.text
    assert first.json()["viewer_role"] == "owner"
    assert first.json()["status"] == "pending"
    assert first.json()["can_manage"] is True

    second = await client.post(
        "/api/v1/restaurants/mine",
        headers=_headers(token),
        json=_business("Taquería Norte"),
    )
    assert second.status_code == 201, second.text
    assert second.json()["id"] != first.json()["id"]

    listed = await client.get("/api/v1/restaurants/mine", headers=_headers(token))
    assert listed.status_code == 200
    names = {row["name"] for row in listed.json()}
    assert names == {"Taquería Centro", "Taquería Norte"}

    other_token = await _register(client, "multi-other@test.com", "Otro Dueño")
    other = await client.get("/api/v1/restaurants/mine", headers=_headers(other_token))
    assert other.status_code == 200
    assert other.json() == []


async def test_create_business_validates_type_and_location(client):
    token = await _register(client, "multi-invalid@test.com", "Dueño Inválido")

    bad_type = await client.post(
        "/api/v1/restaurants/mine",
        headers=_headers(token),
        json=_business("Negocio raro", "invalid"),
    )
    assert bad_type.status_code == 400

    bad_location = await client.post(
        "/api/v1/restaurants/mine",
        headers=_headers(token),
        json={**_business("Negocio lejano"), "lat": 200, "lng": -100},
    )
    assert bad_location.status_code == 400

async def test_affiliation_plans_available(client):
    token = await _register(client, "multi-plans@test.com", "Dueño Planes")
    response = await client.get(
        "/api/v1/restaurants/affiliation-plans", headers=_headers(token)
    )
    assert response.status_code == 200, response.text
    plans = response.json()
    assert {plan["months"] for plan in plans} == {1, 3, 6, 12}
    assert all(float(plan["price"]) > 0 for plan in plans)

async def test_team_roles_are_independent_per_business(client, db_session):
    import uuid
    from app.core.security import decode_access_token
    from app.models.restaurant_user import RestaurantUser

    owner_token = await _register(client, "multi-roles-owner@test.com", "Dueño Roles")
    staff_token = await _register(client, "multi-roles-staff@test.com", "Staff Roles")
    staff_id = uuid.UUID(decode_access_token(staff_token)["sub"])

    first = await client.post(
        "/api/v1/restaurants/mine", headers=_headers(owner_token), json=_business("Negocio Uno")
    )
    second = await client.post(
        "/api/v1/restaurants/mine", headers=_headers(owner_token), json=_business("Negocio Dos")
    )
    assert first.status_code == 201 and second.status_code == 201

    db_session.add_all([
        RestaurantUser(
            restaurant_id=uuid.UUID(first.json()["id"]),
            user_id=staff_id,
            role="manager",
            is_active=True,
        ),
        RestaurantUser(
            restaurant_id=uuid.UUID(second.json()["id"]),
            user_id=staff_id,
            role="staff",
            is_active=True,
        ),
    ])
    await db_session.commit()

    listed = await client.get("/api/v1/restaurants/mine", headers=_headers(staff_token))
    assert listed.status_code == 200, listed.text
    by_name = {row["name"]: row for row in listed.json()}
    assert by_name["Negocio Uno"]["viewer_role"] == "manager"
    assert by_name["Negocio Uno"]["can_manage"] is True
    assert by_name["Negocio Dos"]["viewer_role"] == "staff"
    assert by_name["Negocio Dos"]["can_manage"] is False
