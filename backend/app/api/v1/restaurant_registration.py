"""Public restaurant self-registration (pending admin approval)."""
from __future__ import annotations

import re
import unicodedata
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.db.session import get_db
from app.models.restaurant import Restaurant
from app.models.restaurant_user import RestaurantUser
from app.models.user import User
from app.schemas.restaurant import RestaurantRegistrationCreate
from app.services import email_verification_service, registration_guard
from app.services.email_service import send_restaurant_welcome, email_typo_suggestion
from app.services.push_service import schedule_new_restaurant_registration

router = APIRouter()


def _slugify(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return text or "restaurante"


async def _unique_slug(db: AsyncSession, base: str) -> str:
    slug = _slugify(base)
    candidate = slug
    index = 2
    while True:
        result = await db.execute(select(Restaurant.id).where(Restaurant.slug == candidate))
        if not result.scalar_one_or_none():
            return candidate
        candidate = f"{slug}-{index}"
        index += 1


@router.post("", status_code=201)
async def register_restaurant(
    body: RestaurantRegistrationCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    registration_guard.check_registration(request)
    registration_guard.reject_honeypot(body.website)
    existing = await db.execute(select(User).where(User.email == body.email.lower()))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="Ese correo ya tiene una cuenta. Inicia sesión o usa otro correo.",
        )
    suggestion = email_typo_suggestion(body.email)
    if suggestion:
        raise HTTPException(
            status_code=400,
            detail=(
                f"El correo parece tener un error de escritura. "
                f"¿Quisiste decir {suggestion}?"
            ),
        )

    user = User(
        name=body.owner_name.strip(),
        email=body.email.lower().strip(),
        phone=(body.phone or "").strip() or None,
        password_hash=hash_password(body.password),
        referral_code=uuid.uuid4().hex[:8].upper(),
        is_active=False,
    )
    db.add(user)
    await db.flush()

    restaurant = Restaurant(
        owner_id=user.id,
        name=body.restaurant_name.strip(),
        cuisine=(body.cuisine or "").strip() or None,
        slug=await _unique_slug(db, body.restaurant_name),
        address=body.address.strip(),
        phone=(body.phone or "").strip() or None,
        location=f"SRID=4326;POINT({body.lng} {body.lat})",
        status="pending",
        is_open=False,
        public_page_enabled=False,
        delivery_mode="platform",
        delivery_enabled=(body.business_type not in ("services", "rental", "lodging", "other")),
        pickup_enabled=(body.business_type in ("services", "rental", "lodging", "other")),
        business_type=body.business_type,
        lodging_type=body.lodging_type,
        neighborhood=(body.neighborhood or "").strip() or None,
        landmark=(body.landmark or "").strip() or None,
        catalog_enabled=(body.business_type not in ("rental", "lodging")),
        accepts_custom_requests=(body.business_type not in ("restaurant", "services", "rental", "lodging")),
    )
    db.add(restaurant)
    await db.flush()
    db.add(RestaurantUser(
        restaurant_id=restaurant.id,
        user_id=user.id,
        role="owner",
        is_active=True,
    ))
    await db.commit()

    schedule_new_restaurant_registration(restaurant.id)

    try:
        await email_verification_service.send_verification(db, user)
    except Exception:
        pass

    sent, detail = await send_restaurant_welcome(
        db, user.email, user.name, restaurant.name, pending=True,
    )
    return {
        "status": "pending",
        "restaurant_id": str(restaurant.id),
        "email_sent": sent,
        "email_detail": None if sent else detail,
        "message": (
            "Recibimos tu solicitud. Te enviamos un correo de bienvenida con los manuales. "
            "Podrás iniciar sesión cuando el negocio sea aprobado."
            if sent else
            "Recibimos tu solicitud. Podrás iniciar sesión cuando el negocio sea aprobado."
        ),
    }
