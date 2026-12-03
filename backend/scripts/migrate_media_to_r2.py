"""Migra logos y fotos de menú locales a Cloudflare R2.

Uso:
    python -m scripts.migrate_media_to_r2              # simulación
    python -m scripts.migrate_media_to_r2 --apply      # sube y actualiza BD

Requiere las variables R2_* configuradas. Los archivos locales se conservan
como respaldo; los comprobantes/PDF privados se tratan por separado para no
exponerlos en un bucket público.
"""
import argparse
import asyncio
import mimetypes
from pathlib import Path

from sqlalchemy import select

from app.db.session import async_session
from app.models.menu_item import MenuItem
from app.models.restaurant import Restaurant
from app.services import storage_service
from app.services.file_service import UPLOAD_DIR

PREFIX = "/static/uploads/"


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    uploaded: dict[str, str] = {}
    rows = 0

    async with async_session() as db:
        if not await storage_service.public_enabled(db):
            raise SystemExit("Configura las credenciales de R2 en Administración → Configuración → Imágenes")
        restaurants = (
            await db.execute(select(Restaurant).where(Restaurant.logo_url.isnot(None)))
        ).scalars().all()
        items = (
            await db.execute(select(MenuItem).where(MenuItem.image_url.isnot(None)))
        ).scalars().all()

        targets = [(restaurant, "logo_url") for restaurant in restaurants]
        targets += [(item, "image_url") for item in items]

        for row, field in targets:
            url = getattr(row, field)
            if not url or not url.startswith(PREFIX):
                continue
            filename = Path(url).name
            path = UPLOAD_DIR / filename
            if not path.exists():
                print(f"FALTA {url}")
                continue
            rows += 1
            if not args.apply:
                print(f"SUBIR {url} ({path.stat().st_size / 1024:.1f} KB)")
                continue

            remote = uploaded.get(filename)
            if not remote:
                content_type = mimetypes.guess_type(filename)[0] or "image/webp"
                remote = await storage_service.upload_public(
                    path.read_bytes(), f"uploads/{filename}", content_type, db=db
                )
                if not remote:
                    print(f"ERROR {url}: no se pudo subir")
                    continue
                uploaded[filename] = remote
            setattr(row, field, remote)
            print(f"OK {url} -> {remote}")

        if args.apply:
            await db.commit()
            print("Archivos locales conservados como respaldo.")

    action = "migradas" if args.apply else "por migrar"
    print(f"Imágenes {action}: {rows}; archivos únicos: {len(uploaded) if args.apply else '—'}")


if __name__ == "__main__":
    asyncio.run(main())
