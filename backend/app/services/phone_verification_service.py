"""Generación y validación de códigos de teléfono por WhatsApp."""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.anonymous_cart import AnonymousCart
from app.models.order import Order
from app.models.phone_verification import PhoneVerification
from app.models.user import User
from app.models.user_cart import UserCart
from app.services.order_service import get_setting_value
from app.services.phone_service import normalize_phone
from app.services.whatsapp_service import (
    WhatsAppError,
    send_verification_code,
    whatsapp_config,
)

logger = logging.getLogger(__name__)

CODE_TTL_MINUTES = 10
RESEND_SECONDS = 60
MAX_PER_HOUR = 5
MAX_ATTEMPTS = 5

_SALT = "tupedidojr-phone-verify"
_MAX_AGE = 24 * 60 * 60


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt=_SALT)


def make_token(user: User) -> str:
    """Token firmado para verificar el teléfono actual del usuario."""
    return _serializer().dumps(
        {"uid": str(user.id), "phone": (user.phone or "").strip()}
    )


def read_token(token: str) -> dict:
    """Devuelve {"uid", "phone"} o lanza BadSignature/SignatureExpired."""
    return _serializer().loads(token, max_age=_MAX_AGE)


async def make_link(db: AsyncSession, user: User) -> str:
    base = (
        await get_setting_value(db, "APP_PUBLIC_URL", settings.APP_URL)
    ).rstrip("/")
    return f"{base}/web/verify-phone?token={make_token(user)}"


async def verify(db: AsyncSession, token: str) -> User | None:
    """Verifica el enlace firmado y marca el teléfono como confirmado."""
    try:
        data = read_token(token)
    except (BadSignature, SignatureExpired):
        return None
    try:
        uid = uuid.UUID(str(data.get("uid")))
    except (ValueError, AttributeError, TypeError):
        return None
    user = await db.get(User, uid)
    if not user:
        return None
    phone = str(data.get("phone") or "").strip()
    if not phone or phone != (user.phone or "").strip():
        return None
    if not user.phone_verified:
        user.phone_verified = True
        user.phone_verified_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(user)
    return user


class VerificationError(Exception):
    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


def _hash_code(user_id, phone: str, code: str) -> str:
    message = f"{user_id}:{phone}:{code}".encode()
    return hmac.new(
        settings.SECRET_KEY.encode(), message, hashlib.sha256
    ).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _ttl_minutes(db: AsyncSession) -> int:
    try:
        value = int(
            await get_setting_value(db, "WHATSAPP_CODE_TTL_MIN", "10")
        )
    except (TypeError, ValueError):
        return CODE_TTL_MINUTES
    return max(3, min(value, 30))


async def start_verification(
    db: AsyncSession,
    user: User,
    phone: str,
    *,
    purpose: str = "guest_checkout",
    ip: str | None = None,
) -> PhoneVerification:
    normalized = normalize_phone(phone)
    if len(normalized) != 10:
        raise VerificationError("Escribe un teléfono de 10 dígitos.")

    now = _now()
    last = await db.scalar(
        select(PhoneVerification)
        .where(
            PhoneVerification.user_id == user.id,
            PhoneVerification.phone == normalized,
        )
        .order_by(PhoneVerification.created_at.desc())
        .limit(1)
    )
    if last and last.created_at:
        elapsed = (now - last.created_at).total_seconds()
        if elapsed < RESEND_SECONDS:
            raise VerificationError(
                "Espera un momento antes de pedir otro código.",
                retry_after=int(RESEND_SECONDS - elapsed) + 1,
            )

    since = now - timedelta(hours=1)
    count = await db.scalar(
        select(func.count(PhoneVerification.id)).where(
            PhoneVerification.user_id == user.id,
            PhoneVerification.created_at >= since,
        )
    )
    if int(count or 0) >= MAX_PER_HOUR:
        raise VerificationError(
            "Pediste demasiados códigos. Intenta de nuevo en una hora."
        )

    for old in (
        await db.execute(
            select(PhoneVerification).where(
                PhoneVerification.user_id == user.id,
                PhoneVerification.phone == normalized,
                PhoneVerification.status.in_(("pending", "sent")),
            )
        )
    ).scalars().all():
        old.status = "expired"

    ttl = await _ttl_minutes(db)
    code = f"{secrets.randbelow(1_000_000):06d}"
    config = await whatsapp_config(db)
    provider = "meta" if config["mode"] == "meta" else "manual"
    record = PhoneVerification(
        user_id=user.id,
        phone=normalized,
        code_hash=_hash_code(user.id, normalized, code),
        code_plain=code if provider == "manual" else None,
        purpose=purpose,
        provider=provider,
        status="pending",
        attempts=0,
        max_attempts=MAX_ATTEMPTS,
        expires_at=now + timedelta(minutes=ttl),
        ip=(ip or "")[:64] or None,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)

    if provider == "meta":
        try:
            message_id = await send_verification_code(db, normalized, code)
        except WhatsAppError as exc:
            record.status = "failed"
            record.last_error = exc.message[:300]
            await db.commit()
            raise VerificationError(
                "No pudimos enviar el código por WhatsApp. "
                "Intenta de nuevo en un momento."
            ) from exc
        record.status = "sent"
        record.sent_at = _now()
        record.provider_message_id = message_id
        await db.commit()
        await db.refresh(record)
    else:
        try:
            from app.services.push_service import (
                schedule_admin_phone_verification,
            )

            schedule_admin_phone_verification(str(record.id))
        except Exception:
            logger.debug("No se pudo avisar al admin del código manual")

    return record


async def confirm_verification(
    db: AsyncSession, user: User, phone: str, code: str
) -> User:
    normalized = normalize_phone(phone)
    cleaned = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(normalized) != 10 or len(cleaned) != 6:
        raise VerificationError("Escribe el código de 6 dígitos.")

    record = await db.scalar(
        select(PhoneVerification)
        .where(
            PhoneVerification.user_id == user.id,
            PhoneVerification.phone == normalized,
            PhoneVerification.status.in_(("pending", "sent")),
        )
        .order_by(PhoneVerification.created_at.desc())
        .limit(1)
    )
    if record is None:
        raise VerificationError(
            "No hay un código activo. Pide uno nuevo por WhatsApp."
        )
    now = _now()
    expires = record.expires_at
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires and expires < now:
        record.status = "expired"
        await db.commit()
        raise VerificationError("El código venció. Pide uno nuevo.")

    expected = _hash_code(user.id, normalized, cleaned)
    if not hmac.compare_digest(expected, record.code_hash):
        record.attempts = int(record.attempts or 0) + 1
        if record.attempts >= int(record.max_attempts or MAX_ATTEMPTS):
            record.status = "failed"
            await db.commit()
            raise VerificationError(
                "Demasiados intentos. Pide un código nuevo."
            )
        await db.commit()
        remaining = int(record.max_attempts or MAX_ATTEMPTS) - record.attempts
        raise VerificationError(
            f"Código incorrecto. Te quedan {remaining} intento(s)."
        )

    record.status = "verified"
    record.consumed_at = now
    user.phone = normalized
    user.phone_verified = True
    user.phone_verified_at = now
    from app.services import cart_service

    await cart_service.sync_contact_for_user(db, user)
    await db.commit()
    await db.refresh(user)
    return user


async def resume_user_for_phone(
    db: AsyncSession, current_user: User, phone: str
) -> User | None:
    """Si el teléfono ya pertenece a otra cuenta, reutiliza esa cuenta.

    Se usa cuando alguien entra como invitado y verifica un teléfono que ya
    tenía historial. Nunca aplica a administradores ni a cuentas con 2FA.
    """
    normalized = normalize_phone(phone)
    others = (
        await db.execute(
            select(User).where(
                User.id != current_user.id,
                User.is_active.is_(True),
                User.is_superuser.is_(False),
                User.phone.is_not(None),
            )
        )
    ).scalars().all()
    matches = [
        candidate
        for candidate in others
        if normalize_phone(candidate.phone) == normalized
        and not candidate.totp_enabled
    ]
    if len(matches) != 1:
        return None
    existing = matches[0]

    orders = await db.scalar(
        select(func.count(Order.id)).where(
            Order.user_id == current_user.id
        )
    )
    if int(orders or 0) > 0:
        return None

    guest_cart = await db.scalar(
        select(UserCart).where(UserCart.user_id == current_user.id)
    )
    existing_cart = await db.scalar(
        select(UserCart).where(UserCart.user_id == existing.id)
    )
    if guest_cart is not None and existing_cart is None:
        guest_cart.user_id = existing.id
    anon_rows = await db.execute(
        select(AnonymousCart).where(AnonymousCart.user_id == current_user.id)
    )
    for anon_cart in anon_rows.scalars().all():
        anon_cart.user_id = existing.id
        anon_cart.phone = normalized
        anon_cart.phone_verified = True

    existing.phone = normalized
    existing.phone_verified = True
    existing.phone_verified_at = _now()
    await db.delete(current_user)
    await db.commit()
    await db.refresh(existing)
    return existing


async def pending_manual(
    db: AsyncSession, limit: int = 50
) -> list[tuple[PhoneVerification, User]]:
    now = _now()
    result = await db.execute(
        select(PhoneVerification, User)
        .join(User, User.id == PhoneVerification.user_id)
        .where(
            PhoneVerification.provider == "manual",
            PhoneVerification.status.in_(("pending", "sent")),
            PhoneVerification.expires_at > now,
        )
        .order_by(PhoneVerification.created_at.desc())
        .limit(limit)
    )
    return list(result.all())


async def mark_manual_sent(
    db: AsyncSession, verification_id
) -> PhoneVerification | None:
    record = await db.get(PhoneVerification, verification_id)
    if record is None:
        return None
    if record.status == "pending":
        record.status = "sent"
        record.sent_at = _now()
        await db.commit()
        await db.refresh(record)
    return record
