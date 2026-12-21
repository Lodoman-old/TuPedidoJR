from __future__ import annotations

import json
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.security import create_access_token, hash_password, password_fingerprint, verify_password
from app.db.session import get_db
from app.models.user import User
from app.schemas.auth import (
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    TwoFactorCodeRequest,
    TwoFactorDisableRequest,
    TwoFactorSetupOut,
    TwoFactorVerifyRequest,
    UserOut,
    VerifyEmailRequest,
)
from app.services import cart_service, email_verification_service, registration_guard, totp_service
from app.services.access_log_service import record_access, role_for
from app.services.email_service import send_password_reset, email_typo_suggestion
from app.services.phone_service import normalize_phone, phone_in_use
from app.services.presence_service import touch_last_seen
from app.services.push_service import schedule_admin_duplicate_phone
from app.services.order_service import get_setting_value
from app.services.security_service import client_ip, security_guard

router = APIRouter()
_RESET_SALT = "tupedidojr-password-reset"
_2FA_SALT = "tupedidojr-2fa"


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt=_RESET_SALT)


def _fingerprint(password_hash: str) -> str:
    return password_fingerprint(password_hash)


def _twofa_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt=_2FA_SALT)


def _token_response(user: User) -> TokenResponse:
    token = create_access_token(
        subject=str(user.id),
        extra={"pv": password_fingerprint(user.password_hash)},
    )
    expires_in = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    return TokenResponse(
        access_token=token,
        expires_in=expires_in,
        is_superuser=user.is_superuser,
        is_guest=bool(user.is_guest),
        phone_verified=bool(user.phone_verified),
    )


async def _verified_guest_by_phone(
    db: AsyncSession, phone: str | None
) -> User | None:
    """Encuentra un único invitado con ese teléfono ya verificado."""
    normalized = normalize_phone(phone)
    if len(normalized) != 10:
        return None
    rows = await db.execute(
        select(User).where(
            User.is_guest.is_(True),
            User.is_active.is_(True),
            User.phone_verified.is_(True),
            User.phone.is_not(None),
        )
    )
    matches = [
        user
        for user in rows.scalars().all()
        if normalize_phone(user.phone) == normalized
    ]
    return matches[0] if len(matches) == 1 else None


def _check_second_factor(user: User, code: str) -> tuple[bool, bool]:
    """Devuelve (válido, usó_código_de_recuperación)."""
    return totp_service.check_second_factor(user, code)


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    registration_guard.check_registration(request)
    registration_guard.reject_honeypot(body.website)
    result = await db.execute(select(User).where(User.email == body.email))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email ya registrado")
    phone_owner = await phone_in_use(db, body.phone)
    duplicate_phone = phone_owner is not None
    suggestion = email_typo_suggestion(body.email)
    if suggestion:
        raise HTTPException(
            status_code=400,
            detail=(
                f"El correo parece tener un error de escritura. "
                f"¿Quisiste decir {suggestion}?"
            ),
        )

    referred_by = None
    if body.referral_code:
        ref_result = await db.execute(
            select(User).where(User.referral_code == body.referral_code.strip().upper())
        )
        referrer = ref_result.scalar_one_or_none()
        if not referrer:
            raise HTTPException(status_code=400, detail="Código de referido inválido")
        referred_by = referrer.id

    guest = await _verified_guest_by_phone(db, body.phone)
    if guest is not None and (
        phone_owner is None or phone_owner.id == guest.id
    ):
        # El invitado ya compró y verificó su teléfono: se convierte en cuenta
        # registrada conservando pedidos, carrito e historial.
        guest.name = body.name
        guest.email = body.email
        guest.password_hash = hash_password(body.password)
        guest.is_guest = False
        guest.email_verified = False
        guest.email_verified_at = None
        if body.address:
            guest.address = body.address
        if referred_by:
            guest.referred_by = referred_by
        if not guest.referral_code:
            guest.referral_code = uuid.uuid4().hex[:8].upper()
        await db.commit()
        await db.refresh(guest)
        await touch_last_seen(db, guest, force=True)
        try:
            await email_verification_service.send_verification(db, guest)
        except Exception:
            pass
        return _token_response(guest)

    user = User(
        name=body.name,
        email=body.email,
        phone=body.phone,
        password_hash=hash_password(body.password),
        address=body.address,
        referral_code=uuid.uuid4().hex[:8].upper(),
        referred_by=referred_by,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    if duplicate_phone:
        schedule_admin_duplicate_phone(str(user.id))

    await touch_last_seen(db, user, force=True)

    try:
        await email_verification_service.send_verification(db, user)
    except Exception:
        # El registro no debe fallar si el correo no está configurado.
        pass

    return _token_response(user)


@router.post("/verify-email")
async def verify_email(
    body: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db),
):
    user = await email_verification_service.verify(db, body.token)
    if not user:
        raise HTTPException(
            status_code=400,
            detail="El enlace no es válido o ya venció. Pide uno nuevo.",
        )
    return {"verified": True, "email": user.email}


@router.post("/resend-verification")
async def resend_verification(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.email_verified:
        return {"sent": False, "detail": "Tu correo ya está verificado"}
    sent, detail = await email_verification_service.send_verification(db, current_user)
    return {"sent": sent, "detail": detail}


class GuestProfileRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    phone: str | None = Field(default=None, max_length=20)
    address: str | None = Field(default=None, max_length=300)
    cart_token: str | None = Field(default=None, max_length=64)
    whatsapp_opt_in: bool | None = None


class GuestClaimRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    name: str | None = Field(default=None, min_length=2, max_length=100)


@router.post(
    "/guest", response_model=TokenResponse, status_code=status.HTTP_201_CREATED
)
async def guest_session(request: Request, db: AsyncSession = Depends(get_db)):
    """Crea una sesión de invitado sin pedir correo ni contraseña."""
    registration_guard.check_registration(request)
    guest = User(
        name="Invitado",
        email=f"invitado+{uuid.uuid4().hex}@guest.tupedidojr.com",
        password_hash=hash_password(uuid.uuid4().hex),
        is_guest=True,
        is_active=True,
    )
    db.add(guest)
    await db.commit()
    await db.refresh(guest)
    return _token_response(guest)


@router.patch("/guest/profile", response_model=UserOut)
async def update_guest_profile(
    body: GuestProfileRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Guarda nombre, teléfono y dirección de un invitado."""
    if not current_user.is_guest:
        raise HTTPException(
            status_code=400,
            detail="Esta cuenta ya está registrada.",
        )
    name = body.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Escribe tu nombre.")
    current_user.name = name[:100]
    if body.address is not None:
        current_user.address = body.address.strip()[:300] or None
    if body.phone:
        normalized = normalize_phone(body.phone)
        if len(normalized) != 10:
            raise HTTPException(
                status_code=400,
                detail="Escribe un teléfono de 10 dígitos.",
            )
        if normalized != current_user.phone:
            current_user.phone_verified = False
            current_user.phone_verified_at = None
        current_user.phone = normalized
    if body.cart_token:
        await cart_service.attach_contact(
            db,
            body.cart_token,
            current_user,
            whatsapp_opt_in=body.whatsapp_opt_in,
        )
    await db.commit()
    await db.refresh(current_user)
    return current_user


@router.post("/guest/claim", response_model=TokenResponse)
async def claim_guest_account(
    body: GuestClaimRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Convierte una cuenta de invitado en cuenta con correo y contraseña."""
    if not current_user.is_guest:
        raise HTTPException(
            status_code=400,
            detail="Esta cuenta ya está registrada.",
        )
    email = str(body.email).strip().lower()
    existing = await db.scalar(
        select(User).where(func.lower(User.email) == email)
    )
    if existing and existing.id != current_user.id:
        raise HTTPException(
            status_code=409,
            detail="Ese correo ya está registrado. Inicia sesión.",
        )
    if body.name:
        current_user.name = body.name.strip()[:100]
    current_user.email = email
    current_user.password_hash = hash_password(body.password)
    current_user.is_guest = False
    current_user.email_verified = False
    current_user.email_verified_at = None
    await db.commit()
    await db.refresh(current_user)
    try:
        await email_verification_service.send_verification(db, current_user)
    except Exception:
        pass
    return _token_response(current_user)


@router.post("/login")
async def login(
    body: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    email = str(body.email).strip().lower()
    wait = security_guard.account_locked_for(email)
    if wait > 0:
        minutes = max(1, wait // 60 + 1)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Demasiados intentos para esta cuenta. Espera {minutes} minuto(s).",
        )

    result = await db.execute(select(User).where(User.email == str(body.email).strip()))
    user = result.scalar_one_or_none()
    if not user:
        result = await db.execute(select(User).where(func.lower(User.email) == email))
        user = result.scalar_one_or_none()
    if not user or not verify_password(body.password, user.password_hash):
        security_guard.register_account_failure(email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales inválidas",
        )
    security_guard.reset_account_failures(email)

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Usuario inactivo")

    await touch_last_seen(db, user, force=True)

    if user.is_superuser and user.totp_enabled:
        return {
            "requires_2fa": True,
            "temp_token": _twofa_serializer().dumps({"uid": str(user.id)}),
        }

    await record_access(
        db,
        user,
        role=await role_for(db, user),
        ip=client_ip(request),
        path="/web/login",
        user_agent=request.headers.get("user-agent"),
    )

    return _token_response(user)


@router.get("/me", response_model=UserOut)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user


@router.post("/heartbeat")
async def heartbeat(current_user: User = Depends(get_current_user)):
    """Mantiene al día la última actividad mientras la app está abierta."""
    return {
        "ok": True,
        "last_seen_at": current_user.last_seen_at.isoformat()
        if current_user.last_seen_at
        else None,
    }


@router.post("/device-token")
async def create_device_token(current_user: User = Depends(get_current_user)):
    """Token de larga duración para el teléfono del usuario.

    La app lo guarda tras el primer inicio de sesión y lo desbloquea con la
    huella. Se invalida si la contraseña cambia.
    """
    minutes = 60 * 24 * 365
    token = create_access_token(
        subject=str(current_user.id),
        expires_delta=minutes,
        extra={
            "dev": True,
            "fp": _fingerprint(current_user.password_hash),
            "pv": password_fingerprint(current_user.password_hash),
        },
    )
    return {
        "access_token": token,
        "expires_in": minutes * 60,
        "is_superuser": current_user.is_superuser,
    }


@router.post("/forgot-password")
async def forgot_password(
    body: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(User).where(User.email == body.email.lower()))
    user = result.scalar_one_or_none()
    if user and user.is_active:
        token = _serializer().dumps({
            "uid": str(user.id),
            "fp": _fingerprint(user.password_hash),
        })
        base_url = (
            await get_setting_value(db, "APP_PUBLIC_URL", str(request.base_url).rstrip("/"))
        ).rstrip("/")
        reset_url = f"{base_url}/web/reset-password?token={quote(token)}"
        await send_password_reset(db, user.email, user.name, reset_url)
    return {
        "message": "Si el correo está registrado, recibirás un enlace para restablecer la contraseña."
    }


@router.post("/reset-password")
async def reset_password(
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        payload = _serializer().loads(body.token, max_age=86400)
    except SignatureExpired as exc:
        raise HTTPException(status_code=400, detail="El enlace venció. Solicita otro.") from exc
    except BadSignature as exc:
        raise HTTPException(status_code=400, detail="Enlace inválido") from exc

    try:
        user_id = uuid.UUID(payload.get("uid", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Enlace inválido") from exc
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=400, detail="Usuario no válido")
    if _fingerprint(user.password_hash) != payload.get("fp"):
        raise HTTPException(status_code=400, detail="El enlace ya fue utilizado")

    user.password_hash = hash_password(body.password)
    await db.commit()
    return {"message": "Contraseña actualizada. Ya puedes iniciar sesión."}


@router.get("/2fa/status")
async def twofa_status(current_user: User = Depends(get_current_user)):
    return {
        "enabled": bool(current_user.totp_enabled),
        "is_superuser": current_user.is_superuser,
    }


@router.post("/2fa/setup", response_model=TwoFactorSetupOut)
async def twofa_setup(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Solo administradores pueden activar el doble factor")
    if current_user.totp_enabled:
        raise HTTPException(
            status_code=409,
            detail="El doble factor ya está activo. Desactívalo antes de generar una clave nueva.",
        )
    secret = totp_service.generate_secret()
    codes = totp_service.generate_recovery_codes()
    current_user.totp_secret = secret
    current_user.totp_recovery_codes = json.dumps([totp_service.hash_code(code) for code in codes])
    current_user.totp_enabled = False
    await db.commit()
    uri = totp_service.provisioning_uri(secret, current_user.email)
    qr_svg = ""
    try:
        import segno

        qr_svg = segno.make(uri, error="m").svg_inline(
            scale=5, border=2, dark="#0d1b2a", light="#ffffff"
        )
    except Exception:
        qr_svg = ""
    return TwoFactorSetupOut(
        secret=secret,
        otpauth_uri=uri,
        qr_svg=qr_svg,
        recovery_codes=codes,
    )


@router.post("/2fa/enable")
async def twofa_enable(
    body: TwoFactorCodeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Solo administradores")
    if not current_user.totp_secret:
        raise HTTPException(status_code=400, detail="Primero genera la clave de configuración")
    if not totp_service.verify(current_user.totp_secret, body.code):
        raise HTTPException(status_code=400, detail="Código incorrecto. Revisa la hora de tu teléfono.")
    current_user.totp_enabled = True
    await db.commit()
    return {"ok": True}


@router.post("/2fa/verify", response_model=TokenResponse)
async def twofa_verify(
    body: TwoFactorVerifyRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        payload = _twofa_serializer().loads(body.temp_token, max_age=600)
    except SignatureExpired as exc:
        raise HTTPException(status_code=401, detail="La verificación expiró. Vuelve a iniciar sesión.") from exc
    except BadSignature as exc:
        raise HTTPException(status_code=401, detail="Verificación no válida") from exc

    try:
        user_id = uuid.UUID(payload.get("uid", ""))
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Verificación no válida") from exc

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active or not user.is_superuser or not user.totp_enabled:
        raise HTTPException(status_code=401, detail="Verificación no válida")

    valid, used_recovery = _check_second_factor(user, body.code)
    if not valid:
        raise HTTPException(status_code=401, detail="Código incorrecto")
    await touch_last_seen(db, user, force=True)
    if used_recovery:
        await db.commit()
    return _token_response(user)


@router.post("/2fa/disable")
async def twofa_disable(
    body: TwoFactorDisableRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        raise HTTPException(status_code=403, detail="Solo administradores")
    if not verify_password(body.password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Contraseña incorrecta")
    if current_user.totp_enabled:
        valid, _used = _check_second_factor(current_user, body.code or "")
        if not valid:
            raise HTTPException(
                status_code=400,
                detail="Escribe el código de tu autenticador (o uno de recuperación).",
            )
    current_user.totp_enabled = False
    current_user.totp_secret = None
    current_user.totp_recovery_codes = None
    await db.commit()
    return {"ok": True}
