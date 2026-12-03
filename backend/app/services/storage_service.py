"""Almacenamiento de imágenes públicas en Cloudflare R2.

La configuración se toma del panel de administración (tabla settings) y, si
falta, de las variables de entorno. Si R2 no está configurado, la aplicación
sigue usando el disco local.
"""
import asyncio
import logging
import time
from functools import lru_cache

import boto3
from botocore.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings as env_settings
from app.db.session import async_session
from app.models.setting import Setting

logger = logging.getLogger(__name__)

CONFIG_KEYS = (
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_PUBLIC_BUCKET",
    "R2_PUBLIC_URL",
)
REQUIRED_KEYS = CONFIG_KEYS
_CACHE_SECONDS = 15
_cache: tuple[float, dict[str, str]] | None = None


def reset_cache() -> None:
    global _cache
    _cache = None


async def load_public_config(
    db: AsyncSession | None = None, force: bool = False
) -> dict[str, str]:
    global _cache
    now = time.monotonic()
    if _cache and not force and now - _cache[0] < _CACHE_SECONDS:
        return _cache[1]

    config = {
        key: str(getattr(env_settings, key, "") or "").strip()
        for key in CONFIG_KEYS
    }
    try:
        if db is None:
            async with async_session() as session:
                rows = (
                    await session.execute(
                        select(Setting).where(Setting.key.in_(CONFIG_KEYS))
                    )
                ).scalars().all()
        else:
            rows = (
                await db.execute(select(Setting).where(Setting.key.in_(CONFIG_KEYS)))
            ).scalars().all()
        for row in rows:
            value = str(row.value or "").strip()
            if value:
                config[row.key] = value
    except Exception:
        logger.exception("No se pudo leer la configuración de R2; se usa el entorno")
    _cache = (now, config)
    return config


def configured(config: dict[str, str]) -> bool:
    return all(config.get(key) for key in REQUIRED_KEYS)


@lru_cache(maxsize=4)
def _client(account_id: str, access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


async def public_enabled(db: AsyncSession | None = None) -> bool:
    return configured(await load_public_config(db))


async def upload_public(
    content: bytes, key: str, content_type: str, db: AsyncSession | None = None
) -> str | None:
    """Sube una imagen pública y devuelve su URL. ``None`` si R2 no está activo."""
    config = await load_public_config(db)
    if not configured(config):
        return None
    try:
        client = _client(
            config["R2_ACCOUNT_ID"],
            config["R2_ACCESS_KEY_ID"],
            config["R2_SECRET_ACCESS_KEY"],
        )
        await asyncio.to_thread(
            client.put_object,
            Bucket=config["R2_PUBLIC_BUCKET"],
            Key=key,
            Body=content,
            ContentType=content_type,
            CacheControl="public, max-age=31536000, immutable",
        )
        return f"{config['R2_PUBLIC_URL'].rstrip('/')}/{key.lstrip('/')}"
    except Exception:
        logger.exception("No se pudo subir %s a R2; se usará disco local", key)
        return None


async def delete_public(
    url: str | None, db: AsyncSession | None = None
) -> bool:
    """Borra un objeto público de R2 a partir de su URL."""
    if not url:
        return False
    config = await load_public_config(db)
    if not configured(config):
        return False
    base = config["R2_PUBLIC_URL"].rstrip("/") + "/"
    if not url.startswith(base):
        return False
    key = url[len(base):]
    try:
        client = _client(
            config["R2_ACCOUNT_ID"],
            config["R2_ACCESS_KEY_ID"],
            config["R2_SECRET_ACCESS_KEY"],
        )
        await asyncio.to_thread(
            client.delete_object,
            Bucket=config["R2_PUBLIC_BUCKET"],
            Key=key,
        )
        return True
    except Exception:
        logger.exception("No se pudo borrar %s de R2", key)
        return False
