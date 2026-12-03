"""Rendimiento: assets locales, caché y compresión."""
from httpx import AsyncClient


async def test_login_uses_local_vendor_assets(client: AsyncClient):
    resp = await client.get("/web/login")
    assert resp.status_code == 200
    assert "/static/vendor/bootstrap/bootstrap.min.css" in resp.text
    assert "/static/vendor/bootstrap-icons/bootstrap-icons.min.css" in resp.text
    assert "cdn.jsdelivr.net" not in resp.text


async def test_static_vendor_is_cacheable_and_compressed(client: AsyncClient):
    resp = await client.get(
        "/static/vendor/bootstrap/bootstrap.min.css",
        headers={"Accept-Encoding": "gzip"},
    )
    assert resp.status_code == 200
    cache = resp.headers.get("cache-control", "")
    assert "public" in cache
    assert "max-age" in cache
    assert "immutable" in cache
    assert resp.headers.get("content-encoding") == "gzip"


async def test_uploaded_images_have_long_cache(client: AsyncClient):
    resp = await client.get("/static/vendor/leaflet/leaflet.js")
    assert resp.status_code == 200
    assert "max-age" in resp.headers.get("cache-control", "")
