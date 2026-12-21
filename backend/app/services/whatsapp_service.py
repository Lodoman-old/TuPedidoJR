"""Envío de códigos por WhatsApp con la API oficial de Meta."""
from __future__ import annotations

import logging

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.order_service import get_setting_value
from app.services.phone_service import normalize_phone

logger = logging.getLogger(__name__)


class WhatsAppError(Exception):
    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def to_e164_mx(phone: str | None) -> str:
    normalized = normalize_phone(phone)
    if len(normalized) == 10:
        return f"52{normalized}"
    return normalized


async def whatsapp_config(db: AsyncSession) -> dict:
    return {
        "mode": (
            await get_setting_value(db, "WHATSAPP_VERIFICATION_MODE", "manual")
        ).strip().lower(),
        "token": (await get_setting_value(db, "WHATSAPP_API_TOKEN", "")).strip(),
        "phone_number_id": (
            await get_setting_value(db, "WHATSAPP_PHONE_NUMBER_ID", "")
        ).strip(),
        "template": (
            await get_setting_value(
                db, "WHATSAPP_TEMPLATE_NAME", "codigo_confirmacion"
            )
        ).strip(),
        "language": (
            await get_setting_value(db, "WHATSAPP_TEMPLATE_LANG", "es_MX")
        ).strip(),
        "version": (
            await get_setting_value(db, "WHATSAPP_API_VERSION", "v23.0")
        ).strip(),
    }


def is_meta_ready(config: dict) -> bool:
    return bool(
        config.get("mode") == "meta"
        and config.get("token")
        and config.get("phone_number_id")
        and config.get("template")
    )


async def _send_template_message(
    db: AsyncSession,
    phone: str,
    template_name: str,
    parameters: list[str],
) -> str | None:
    config = await whatsapp_config(db)
    if config["mode"] != "meta":
        return None
    if not (
        config["token"]
        and config["phone_number_id"]
        and template_name.strip()
    ):
        raise WhatsAppError(
            "WhatsApp automático no está configurado. Falta el token, "
            "el Phone Number ID o la plantilla."
        )
    url = (
        f"https://graph.facebook.com/{config['version']}/"
        f"{config['phone_number_id']}/messages"
    )
    payload = {
        "messaging_product": "whatsapp",
        "to": to_e164_mx(phone),
        "type": "template",
        "template": {
            "name": template_name.strip(),
            "language": {"code": config["language"]},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": str(value)}
                        for value in parameters
                    ],
                }
            ] if parameters else [],
        },
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {config['token']}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except Exception as exc:
        logger.exception("No se pudo contactar a Meta WhatsApp")
        raise WhatsAppError("No se pudo contactar a WhatsApp.") from exc

    if response.status_code >= 400:
        detail = ""
        try:
            body = response.json()
            error = body.get("error") or {}
            detail = str(error.get("message") or body.get("error") or "")
        except ValueError:
            detail = response.text[:200]
        logger.warning(
            "Meta WhatsApp respondió %s: %s",
            response.status_code,
            response.text[:300],
        )
        raise WhatsAppError(
            detail[:300] or "WhatsApp rechazó el mensaje.",
            status_code=response.status_code,
        )
    try:
        data = response.json()
    except ValueError:
        return None
    messages = data.get("messages") or []
    if messages:
        return str(messages[0].get("id") or "") or None
    return None


async def send_cart_reminder(
    db: AsyncSession,
    phone: str,
    customer_name: str,
    business_name: str,
    recovery_url: str,
) -> str | None:
    """Envía plantilla aprobada de recordatorio de carrito (si está activa)."""
    enabled = (
        await get_setting_value(db, "WHATSAPP_CART_REMINDER_ENABLED", "false")
    ).strip().lower() == "true"
    if not enabled:
        return None
    template_name = (
        await get_setting_value(
            db, "WHATSAPP_CART_REMINDER_TEMPLATE", "recordatorio_carrito"
        )
    ).strip()
    if not template_name:
        return None
    name = (customer_name or "").strip() or "cliente"
    return await _send_template_message(
        db,
        phone,
        template_name,
        [name, business_name or "TuPedidoJR", recovery_url],
    )


async def send_verification_code(
    db: AsyncSession, phone: str, code: str
) -> str | None:
    """Envía el código por plantilla de autenticación de Meta.

    Devuelve el id del mensaje. Lanza WhatsAppError si no se pudo enviar.
    """
    config = await whatsapp_config(db)
    if config["mode"] != "meta":
        return None
    if not is_meta_ready(config):
        raise WhatsAppError(
            "WhatsApp automático no está configurado. Falta el token, "
            "el Phone Number ID o la plantilla."
        )

    url = (
        f"https://graph.facebook.com/{config['version']}/"
        f"{config['phone_number_id']}/messages"
    )
    payload = {
        "messaging_product": "whatsapp",
        "to": to_e164_mx(phone),
        "type": "template",
        "template": {
            "name": config["template"],
            "language": {"code": config["language"]},
            "components": [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": code}],
                }
            ],
        },
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {config['token']}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except Exception as exc:
        logger.exception("No se pudo contactar a Meta WhatsApp")
        raise WhatsAppError("No se pudo contactar a WhatsApp.") from exc

    if response.status_code >= 400:
        detail = ""
        try:
            body = response.json()
            error = body.get("error") or {}
            detail = str(error.get("message") or body.get("error") or "")
        except ValueError:
            detail = response.text[:200]
        logger.warning(
            "Meta WhatsApp respondió %s: %s",
            response.status_code,
            response.text[:300],
        )
        raise WhatsAppError(
            detail[:300] or "WhatsApp rechazó el mensaje.",
            status_code=response.status_code,
        )

    try:
        data = response.json()
    except ValueError:
        return None
    messages = data.get("messages") or []
    if messages:
        return str(messages[0].get("id") or "") or None
    return None
