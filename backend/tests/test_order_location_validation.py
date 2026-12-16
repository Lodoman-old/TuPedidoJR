"""Validación de dirección contra el pin de entrega."""
import pytest

from app.services import location_validation_service as lvs


@pytest.fixture(autouse=True)
def enable_validation(monkeypatch):
    monkeypatch.setattr(lvs, "_is_testing", lambda: False)


def _result(lat, lng, road="Calle 5 de Mayo", approximate=False):
    return {
        "lat": lat,
        "lng": lng,
        "road": road,
        "display_name": f"{road}, Juventino Rosas",
        "approximate": approximate,
        "source": "local_street" if approximate else "osm",
    }


@pytest.mark.asyncio
async def test_address_matches_pin_uses_geocoded_coordinates(monkeypatch):
    async def fake_geocode(*args, **kwargs):
        return [_result(20.6400, -100.9900)]

    monkeypatch.setattr(lvs, "geocode_structured", fake_geocode)
    result = await lvs.validate_delivery_location(
        street="Calle 5 de Mayo 100",
        neighborhood="Centro",
        postal_code="38240",
        full_address="Calle 5 de Mayo 100, Centro",
        pin_lat=20.6405,
        pin_lng=-100.9905,
    )
    assert result.status == "ok"
    assert result.use_geocoded_for_fee is True
    assert result.fee_lat == 20.64
    assert result.distance_m is not None and result.distance_m < 500


@pytest.mark.asyncio
async def test_address_far_from_pin_is_rejected(monkeypatch):
    async def fake_geocode(*args, **kwargs):
        return [_result(20.6400, -100.9900)]

    monkeypatch.setattr(lvs, "geocode_structured", fake_geocode)
    result = await lvs.validate_delivery_location(
        street="Calle 5 de Mayo 100",
        neighborhood="Centro",
        postal_code="38240",
        full_address="Calle 5 de Mayo 100, Centro",
        pin_lat=20.6600,
        pin_lng=-101.0000,
        pin_confirmed=True,
    )
    assert result.status == "mismatch"
    assert "no coincide" in result.message.lower()


@pytest.mark.asyncio
async def test_unknown_address_requires_confirmation(monkeypatch):
    async def fake_geocode(*args, **kwargs):
        return []

    async def fake_address(*args, **kwargs):
        return []

    monkeypatch.setattr(lvs, "geocode_structured", fake_geocode)
    monkeypatch.setattr(lvs, "geocode_address", fake_address)

    confirm = await lvs.validate_delivery_location(
        street="Camino sin nombre s/n",
        neighborhood="Comunidad rural",
        postal_code=None,
        full_address="Camino sin nombre s/n, Comunidad rural",
        pin_lat=20.64,
        pin_lng=-100.99,
    )
    assert confirm.status == "confirm"

    allowed = await lvs.validate_delivery_location(
        street="Camino sin nombre s/n",
        neighborhood="Comunidad rural",
        postal_code=None,
        full_address="Camino sin nombre s/n, Comunidad rural",
        pin_lat=20.64,
        pin_lng=-100.99,
        pin_confirmed=True,
    )
    assert allowed.status == "ok"
    assert allowed.use_geocoded_for_fee is False


@pytest.mark.asyncio
async def test_approximate_local_street_allows_nearby_pin(monkeypatch):
    async def fake_geocode(*args, **kwargs):
        return [_result(20.6400, -100.9900, road="Calle Hidalgo", approximate=True)]

    monkeypatch.setattr(lvs, "geocode_structured", fake_geocode)
    result = await lvs.validate_delivery_location(
        street="Calle Hidalgo 89",
        neighborhood="Centro",
        postal_code="38240",
        full_address="Calle Hidalgo 89, Centro",
        pin_lat=20.6490,
        pin_lng=-100.9900,
    )
    assert result.status == "ok"
    assert result.use_geocoded_for_fee is True
