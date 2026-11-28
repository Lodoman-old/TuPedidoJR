"""Verificación de teléfono por WhatsApp para invitados."""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.security import create_access_token, password_fingerprint
from app.db.session import get_db
from app.models.user import User
from app.services.phone_verification_service import (
    VerificationError,
    confirm_verification,
    resume_user_for_phone,
    start_verification,
)
from app.services.security_service import client_ip

router = APIRouter()


class PhoneStart(BaseModel):
    phone: str = Field(..., min_length=10, max_length=20)
    purpose: str = Field(default="guest_checkout", max_length=30)


class PhoneConfirm(BaseModel):
    phone: str = Field(..., min_length=10, max_length=20)
    code: str = Field(..., min_length=4, max_length=10)


@router.post("/whatsapp/start", status_code=202)
async def whatsapp_start(
    body: PhoneStart,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        record = await start_verification(
            db,
            current_user,
            body.phone,
            purpose=body.purpose,
            ip=client_ip(request),
        )
    except VerificationError as exc:
        headers = (
            {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        )
        raise HTTPException(
            status_code=429 if exc.retry_after else 400,
            detail=exc.message,
            headers=headers,
        ) from exc
    return {
        "ok": True,
        "manual": record.provider == "manual",
        "expires_at": record.expires_at.isoformat()
        if record.expires_at
        else None,
        "message": (
            "Un administrador enviará tu código por WhatsApp."
            if record.provider == "manual"
            else "Te enviamos un código por WhatsApp."
        ),
    }


@router.post("/whatsapp/confirm")
async def whatsapp_confirm(
    body: PhoneConfirm,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        user = await confirm_verification(
            db, current_user, body.phone, body.code
        )
    except VerificationError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc

    resumed = None
    if user.is_guest:
        resumed = await resume_user_for_phone(db, user, body.phone)
    if resumed is not None:
        token = create_access_token(
            subject=str(resumed.id),
            extra={"pv": password_fingerprint(resumed.password_hash)},
        )
        return {
            "ok": True,
            "switched": True,
            "access_token": token,
            "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            "is_superuser": bool(resumed.is_superuser),
            "is_guest": bool(resumed.is_guest),
            "name": resumed.name,
            "phone": resumed.phone,
            "phone_verified": True,
        }
    return {
        "ok": True,
        "switched": False,
        "phone": user.phone,
        "phone_verified": user.phone_verified,
    }


@router.get("/whatsapp/status")
async def whatsapp_status(current_user: User = Depends(get_current_user)):
    return {
        "phone": current_user.phone,
        "phone_verified": bool(current_user.phone_verified),
        "is_guest": bool(current_user.is_guest),
    }
