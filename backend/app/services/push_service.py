import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from jose import jwt
from sqlalchemy import select, text

from app.db.session import async_session
from app.core.config import settings
from app.models.delivery_person import DeliveryPerson
from app.models.lodging_review import LodgingReview
from app.models.mandado import Mandado
from app.models.order import Order
from app.models.order_chat_message import OrderChatMessage
from app.models.booking_chat_message import BookingChatMessage
from app.models.service_chat_message import ServiceChatMessage
from app.models.chat_flags import ChatMute
from app.models.rental_booking import RentalBooking
from app.models.appointment import Appointment
from app.models.business_service import BusinessService
from app.models.business_staff import BusinessStaff
from app.models.push_token import PushToken
from app.models.phone_verification import PhoneVerification
from app.models.reservation import Reservation
from app.models.restaurant import Restaurant
from app.models.review import Review
from app.models.shipment import Shipment
from app.models.store_request import StoreRequest
from app.models.restaurant_user import RestaurantUser
from app.models.setting import Setting
from app.models.user import User
from app.services.restaurant_access import MANAGE_ROLES, ORDER_ROLES
from app.services.chat_realtime import publish

logger = logging.getLogger(__name__)

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_ENDPOINT = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"

PUSH_ENABLED = "PUSH_ENABLED"
FCM_SERVICE_ACCOUNT_JSON = "FCM_SERVICE_ACCOUNT_JSON"
FCM_WEB_CONFIG_JSON = "FCM_WEB_CONFIG_JSON"
FCM_VAPID_KEY = "FCM_VAPID_KEY"
FCM_ANDROID_CONFIG_JSON = "FCM_ANDROID_CONFIG_JSON"

STATUS_MESSAGES = {    "pending": ("Pedido recibido", "Recibimos tu pedido y lo enviamos al negocio."),
    "confirmed": ("Pedido confirmado", "El negocio confirmó tu pedido."),
    "awaiting_courier": (
        "Esperando repartidor",
        "Tu pedido está lejos: un repartidor debe aceptarlo antes de que el negocio lo prepare.",
    ),
    "preparing": ("Preparando tu pedido", "El negocio está preparando tu pedido."),
    "ready": ("Pedido listo", "Tu pedido está listo y espera al repartidor."),
    "in_delivery": ("Repartidor en camino", "Tu pedido ya va en camino."),
    "picked_up": ("Pedido recogido", "El repartidor recogió tu pedido."),
    "delivered": ("Pedido entregado", "¡Buen provecho! Tu pedido fue entregado."),
    "delivery_failed": (
        "No se pudo entregar",
        "El repartidor no pudo entregar tu pedido. Revisa el detalle o contacta a soporte.",
    ),
    "cancelled": ("Pedido cancelado", "Tu pedido fue cancelado."),
}

MANDADO_MESSAGES = {
    "accepted": ("Mandado aceptado", "Un repartidor aceptó tu mandado."),
    "purchased": ("Compra realizada", "El repartidor realizó la compra de tu mandado."),
    "completed": ("Mandado entregado", "Tu mandado fue entregado."),
    "cancelled": ("Mandado cancelado", "Tu mandado fue cancelado."),
}

# Estilo visual de la notificación: imagen grande y color de acento.
STYLE_IMAGES = {
    "green": ("/static/notif_green.png", "#2E7D32"),
    "amber": ("/static/notif_amber.png", "#F9A825"),
    "red": ("/static/notif_red.png", "#C62828"),
}
STATUS_STYLES = {
    "pending": "amber",
    "confirmed": "amber",
    "awaiting_courier": "amber",
    "preparing": "amber",
    "ready": "red",
    "in_delivery": "amber",
    "picked_up": "amber",
    "delivered": "green",
    "delivery_failed": "red",
    "cancelled": "red",
}

RESERVATION_MESSAGES = {
    "requested": (
        "Reservación recibida",
        "Tu solicitud fue enviada al restaurante. Te avisaremos cuando la confirme.",
    ),
    "confirmed": (
        "Reservación confirmada",
        "El restaurante confirmó tu reservación. ¡Te esperamos!",
    ),
    "rejected": (
        "Reservación no disponible",
        "El restaurante no pudo aceptar la reservación en ese horario.",
    ),
    "seated": (
        "Mesa lista",
        "El restaurante te está esperando.",
    ),
    "completed": (
        "Reservación completada",
        "Gracias por visitar el restaurante.",
    ),
    "no_show": (
        "Reservación no-show",
        "El restaurante marcó la reservación como no-show.",
    ),
    "cancelled": (
        "Reservación cancelada",
        "La reservación fue cancelada.",
    ),
}

RESERVATION_STYLES = {
    "requested": "amber",
    "confirmed": "green",
    "rejected": "red",
    "seated": "green",
    "completed": "green",
    "no_show": "red",
    "cancelled": "red",
}

# access_token cache: project_id -> (token, expires_at_epoch)
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


async def get_setting(db, key: str, default: str = "") -> str:
    result = await db.execute(select(Setting).where(Setting.key == key))
    setting = result.scalar_one_or_none()
    return setting.value if setting and setting.value is not None else default


async def set_setting(db, key: str, value: str, description: str | None = None) -> None:
    result = await db.execute(select(Setting).where(Setting.key == key))
    setting = result.scalar_one_or_none()
    if setting:
        setting.value = value
        if description:
            setting.description = description
    else:
        db.add(Setting(key=key, value=value, description=description))


def _load_json(value: str | None) -> dict | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


async def get_public_config(db) -> dict:
    enabled = (await get_setting(db, PUSH_ENABLED, "false")).lower() == "true"
    web_config = _load_json(await get_setting(db, FCM_WEB_CONFIG_JSON))
    android_config = _load_json(await get_setting(db, FCM_ANDROID_CONFIG_JSON))
    vapid_key = await get_setting(db, FCM_VAPID_KEY) or None
    if not enabled:
        return {"enabled": False, "web_config": None, "android_config": None, "vapid_key": None}
    return {
        "enabled": True,
        "web_config": web_config,
        "android_config": android_config,
        "vapid_key": vapid_key,
    }


async def get_admin_config(db) -> dict:
    enabled = (await get_setting(db, PUSH_ENABLED, "false")).lower() == "true"
    service_account = _load_json(await get_setting(db, FCM_SERVICE_ACCOUNT_JSON))
    web_config = _load_json(await get_setting(db, FCM_WEB_CONFIG_JSON))
    android_config = _load_json(await get_setting(db, FCM_ANDROID_CONFIG_JSON))
    vapid_key = await get_setting(db, FCM_VAPID_KEY) or None
    tokens_count = len(
        (await db.execute(select(PushToken.id).where(PushToken.is_active.is_(True)))).scalars().all()
    )
    return {
        "enabled": enabled,
        "has_service_account": bool(service_account),
        "project_id": (service_account or {}).get("project_id"),
        "web_config": web_config,
        "android_config": android_config,
        "vapid_key": vapid_key,
        "tokens_count": tokens_count,
    }


async def _get_access_token(service_account: dict) -> str:
    project_id = service_account.get("project_id")
    if not project_id:
        raise ValueError("El service account no tiene project_id")

    cached = _TOKEN_CACHE.get(project_id)
    if cached and cached[1] > time.time() + 30:
        return cached[0]

    now = int(time.time())
    claims = {
        "iss": service_account["client_email"],
        "scope": FCM_SCOPE,
        "aud": service_account.get("token_uri", "https://oauth2.googleapis.com/token"),
        "iat": now,
        "exp": now + 3600,
    }
    assertion = jwt.encode(claims, service_account["private_key"], algorithm="RS256")

    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            claims["aud"],
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
    if response.status_code >= 400:
        raise RuntimeError(f"No se pudo obtener token de Google: {response.text[:300]}")

    data = response.json()
    token = data["access_token"]
    expires_in = int(data.get("expires_in", 3600))
    _TOKEN_CACHE[project_id] = (token, time.time() + expires_in)
    return token


async def send_to_tokens(
    db,
    tokens: list[PushToken],
    title: str,
    body: str,
    data: dict | None = None,
    style: str | None = None,
) -> dict:
    """Send an FCM notification. Returns {sent, failed, deactivated}."""
    stats = {"sent": 0, "failed": 0, "deactivated": 0}
    if not tokens:
        return stats

    enabled = (await get_setting(db, PUSH_ENABLED, "false")).lower() == "true"
    service_account = _load_json(await get_setting(db, FCM_SERVICE_ACCOUNT_JSON))
    if not enabled or not service_account:
        return stats

    try:
        access_token = await _get_access_token(service_account)
    except Exception as exc:
        logger.error("FCM auth failed: %s", exc)
        return stats

    project_id = service_account["project_id"]
    url = FCM_ENDPOINT.format(project_id=project_id)
    payload_data = {str(k): str(v) for k, v in (data or {}).items()}

    base_url = (settings.APP_URL or "").rstrip("/")
    image_path, accent = STYLE_IMAGES.get(
        style or "", ("/static/logo_notification_circle.png", "#1B2F6B")
    )
    event_type = str((data or {}).get("type") or "")
    logo_url = f"{base_url}{image_path}" if base_url else image_path
    priority_alert = event_type in ("new_order", "available_order")
    android_notification: dict = {
        "icon": "ic_stat_tup",
        "color": accent,
        "channel_id": "orders_high_v2" if priority_alert else "orders_high",
    }
    if priority_alert:
        android_notification["sound"] = "order_alert"
    if base_url:
        android_notification["image"] = logo_url

    async with httpx.AsyncClient(timeout=15) as client:
        for push_token in tokens:
            payload = {
                "message": {
                    "token": push_token.token,
                    "notification": {"title": title, "body": body},
                    "data": payload_data,
                    "android": {
                        "priority": "high",
                        "notification": android_notification,
                    },
                    "webpush": {
                        "headers": {"Urgency": "high"},
                        "notification": {"icon": logo_url},
                    },
                }
            }
            try:
                response = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {access_token}"},
                    json=payload,
                )
                if response.status_code < 400:
                    stats["sent"] += 1
                    continue

                stats["failed"] += 1
                error_text = response.text
                if response.status_code == 404 or "UNREGISTERED" in error_text or "NOT_FOUND" in error_text:
                    push_token.is_active = False
                    stats["deactivated"] += 1
                else:
                    logger.warning("FCM send failed (%s): %s", response.status_code, error_text[:300])
            except Exception as exc:
                stats["failed"] += 1
                logger.warning("FCM send exception: %s", exc)

    await db.commit()
    return stats


async def send_to_user(db, user_id, title: str, body: str, data: dict | None = None, style: str | None = None) -> dict:
    result = await db.execute(
        select(PushToken).where(PushToken.user_id == user_id, PushToken.is_active.is_(True))
    )
    return await send_to_tokens(db, list(result.scalars().all()), title, body, data, style)


async def _muted_user_ids(db, scope: str, user_ids: set) -> set:
    if not user_ids:
        return set()
    rows = await db.execute(
        select(ChatMute.user_id).where(
            ChatMute.scope == scope,
            ChatMute.user_id.in_(user_ids),
        )
    )
    return set(rows.scalars().all())


async def _notify_chat_message(message_id: str) -> None:
    """Avisa a la otra parte del chat sin exponer teléfonos ni datos personales."""
    try:
        async with async_session() as db:
            try:
                message_uuid = uuid.UUID(message_id)
            except ValueError:
                return
            message = await db.get(OrderChatMessage, message_uuid)
            if not message or message.deleted_at:
                return
            order = await db.get(Order, message.order_id)
            if not order:
                return

            recipients: set = set()
            if message.channel == "business_courier":
                if message.sender_role == "business" and order.delivery_person_id:
                    courier = await db.get(DeliveryPerson, order.delivery_person_id)
                    if courier and courier.user_id:
                        recipients.add(courier.user_id)
                elif message.sender_role == "courier":
                    recipients = await _restaurant_user_ids(db, order.restaurant_id)
            elif message.sender_role == "customer":
                if message.channel == "business":
                    recipients = await _restaurant_user_ids(db, order.restaurant_id)
                elif message.channel == "courier" and order.delivery_person_id:
                    courier = await db.get(DeliveryPerson, order.delivery_person_id)
                    if courier and courier.user_id:
                        recipients.add(courier.user_id)
            else:
                recipients.add(order.user_id)
            recipients.discard(message.sender_user_id)
            if not recipients:
                return

            await publish(
                recipients,
                {
                    "type": "chat_message",
                    "kind": "order",
                    "ref": str(order.id),
                    "channel": message.channel,
                    "role": message.sender_role,
                },
            )
            muted = await _muted_user_ids(
                db, f"order:{order.id}:{message.channel}", recipients
            )

            preview = (message.body or "").strip()
            if not preview and message.attachment_url:
                preview = "Foto"
            preview = preview[:90]
            for user_id in recipients - muted:
                if message.channel == "business_courier":
                    if message.sender_role == "courier":
                        click_url = (
                            f"/web/restaurants/{order.restaurant_id}/orders"
                            f"?chat_order={order.id}&channel=business_courier"
                        )
                    else:
                        click_url = (
                            f"/web/delivery?chat_order={order.id}"
                            f"&channel=business_courier"
                        )
                elif message.sender_role == "customer":
                    if message.channel == "business":
                        click_url = (
                            f"/web/restaurants/{order.restaurant_id}/orders"
                            f"?chat_order={order.id}&channel=business"
                        )
                    else:
                        click_url = f"/web/delivery?chat_order={order.id}&channel=courier"
                else:
                    click_url = f"/web/orders/{order.id}?chat={message.channel}"
                await send_to_user(
                    db,
                    user_id,
                    "Nuevo mensaje en tu pedido",
                    f"#{str(order.id)[:8]}: {preview}",
                    {
                        "type": "chat",
                        "order_id": str(order.id),
                        "channel": message.channel,
                        "url": click_url,
                    },
                )
    except Exception:
        logger.exception("No se pudo notificar el mensaje de chat")


def schedule_chat_message(message_id: str) -> None:
    asyncio.create_task(_notify_chat_message(message_id))


async def _notify_booking_chat(message_id: str) -> None:
    try:
        async with async_session() as db:
            try:
                message_uuid = uuid.UUID(message_id)
            except ValueError:
                return
            message = await db.get(BookingChatMessage, message_uuid)
            if not message or message.deleted_at:
                return
            if message.sender_role == "customer":
                recipients = await _restaurant_user_ids(db, message.restaurant_id)
            else:
                recipients = {message.client_user_id} if message.client_user_id else set()
            recipients.discard(message.sender_user_id)
            if not recipients:
                return

            await publish(
                recipients,
                {
                    "type": "chat_message",
                    "kind": message.context_type,
                    "ref": str(message.context_id),
                    "channel": None,
                    "role": message.sender_role,
                },
            )
            muted = await _muted_user_ids(
                db,
                f"{message.context_type}:{message.context_id}:",
                recipients,
            )

            preview = (message.body or "").strip()
            if not preview and message.attachment_url:
                preview = "Foto"
            preview = preview[:90]
            if message.sender_role == "customer":
                if message.context_type == "appointment":
                    click_url = (
                        f"/web/restaurants/{message.restaurant_id}/agenda"
                        f"?chat=appointment&id={message.context_id}"
                    )
                elif message.context_type == "rental":
                    click_url = (
                        f"/web/restaurants/{message.restaurant_id}/rentals"
                        f"?chat=rental&id={message.context_id}"
                    )
                else:
                    click_url = (
                        f"/web/restaurants/{message.restaurant_id}/lodging"
                        f"?chat=lodging&id={message.context_id}"
                    )
            elif message.context_type == "appointment":
                click_url = f"/web/my-appointments?chat=appointment&id={message.context_id}"
            else:
                click_url = f"/web/my-rentals?chat={message.context_type}&id={message.context_id}"

            for user_id in recipients - muted:
                await send_to_user(
                    db,
                    user_id,
                    "Nuevo mensaje en tu reserva",
                    preview,
                    {
                        "type": "booking_chat",
                        "context_type": message.context_type,
                        "context_id": str(message.context_id),
                        "url": click_url,
                    },
                )
    except Exception:
        logger.exception("No se pudo notificar el mensaje de reserva")


def schedule_booking_chat(message_id: str) -> None:
    asyncio.create_task(_notify_booking_chat(message_id))


async def _notify_service_chat(message_id: str) -> None:
    try:
        async with async_session() as db:
            try:
                message_uuid = uuid.UUID(message_id)
            except ValueError:
                return
            message = await db.get(ServiceChatMessage, message_uuid)
            if not message or message.deleted_at:
                return

            recipients: set = set()
            if message.sender_role == "customer":
                if message.context_type == "mandado":
                    if message.courier_user_id:
                        recipients.add(message.courier_user_id)
                elif message.restaurant_id:
                    recipients = await _restaurant_user_ids(db, message.restaurant_id)
            elif message.sender_role == "business":
                if message.context_type == "shipment":
                    if message.courier_user_id:
                        recipients.add(message.courier_user_id)
                elif message.client_user_id:
                    recipients.add(message.client_user_id)
            elif message.sender_role == "courier":
                if message.context_type == "shipment" and message.restaurant_id:
                    recipients = await _restaurant_user_ids(db, message.restaurant_id)
                elif message.client_user_id:
                    recipients.add(message.client_user_id)
            recipients.discard(message.sender_user_id)
            if not recipients:
                return

            await publish(
                recipients,
                {
                    "type": "chat_message",
                    "kind": message.context_type,
                    "ref": str(message.context_id),
                    "channel": None,
                    "role": message.sender_role,
                },
            )
            muted = await _muted_user_ids(
                db,
                f"{message.context_type}:{message.context_id}:",
                recipients,
            )

            preview = (message.body or "").strip()
            if not preview and message.attachment_url:
                preview = "Foto"
            preview = preview[:90]

            if message.sender_role == "customer":
                if message.context_type == "mandado":
                    click_url = f"/web/delivery?chat=mandado&id={message.context_id}"
                elif message.context_type == "reservation":
                    click_url = (
                        f"/web/restaurants/{message.restaurant_id}/reservations"
                        f"?chat=reservation&id={message.context_id}"
                    )
                else:
                    click_url = (
                        f"/web/restaurants/{message.restaurant_id}/requests"
                        f"?chat=store_request&id={message.context_id}"
                    )
            elif message.sender_role == "business":
                if message.context_type == "shipment":
                    click_url = f"/web/delivery?chat=shipment&id={message.context_id}"
                else:
                    patient_path = (
                        "reservations"
                        if message.context_type == "reservation"
                        else "store-requests"
                    )
                    click_url = f"/web/{patient_path}/{message.context_id}?chat={message.context_type}"
            else:
                if message.context_type == "shipment":
                    click_url = (
                        f"/web/restaurants/{message.restaurant_id}/shipments"
                        f"?chat=shipment&id={message.context_id}"
                    )
                else:
                    click_url = f"/web/mandados/{message.context_id}?chat=mandado"

            for user_id in recipients - muted:
                await send_to_user(
                    db,
                    user_id,
                    "Nuevo mensaje en tu servicio",
                    preview,
                    {
                        "type": "service_chat",
                        "context_type": message.context_type,
                        "context_id": str(message.context_id),
                        "url": click_url,
                    },
                )
    except Exception:
        logger.exception("No se pudo notificar el mensaje de servicio")


def schedule_service_chat(message_id: str) -> None:
    asyncio.create_task(_notify_service_chat(message_id))


async def _eta_minutes(db, order) -> int | None:
    """Tiempo estimado en minutos usando la ruta real hasta el cliente."""
    try:
        row = (
            await db.execute(
                text(
                    "SELECT "
                    "ST_Y(dp.current_location::geometry) AS dlat, "
                    "ST_X(dp.current_location::geometry) AS dlng, "
                    "ST_Y(o.delivery_location::geometry) AS olat, "
                    "ST_X(o.delivery_location::geometry) AS olng "
                    "FROM delivery_persons dp, orders o "
                    "WHERE dp.id = :dp AND o.id = :oid"
                ),
                {"dp": order.delivery_person_id, "oid": order.id},
            )
        ).mappings().first()
        if not row or row["dlat"] is None or row["dlng"] is None:
            return None
        from app.services.route_service import route_info

        _distance, duration_min, _source = await route_info(
            db,
            float(row["dlat"]),
            float(row["dlng"]),
            float(row["olat"]),
            float(row["olng"]),
        )
        return max(2, round(duration_min))
    except Exception:
        return None


async def notify_order_status(order_id: str, status: str) -> None:
    """Fire-and-forget notification to the customer when an order changes status."""
    if status not in STATUS_MESSAGES:
        return
    title, body = STATUS_MESSAGES[status]
    try:
        async with async_session() as db:
            result = await db.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order:
                return
            if status in ("in_delivery", "picked_up") and order.delivery_person_id:
                minutes = await _eta_minutes(db, order)
                if minutes:
                    body = f"{body} Llega en aproximadamente {minutes} min."
            if status == "cancelled":
                reason = (order.cancellation_reason or "").strip()
                if reason:
                    body = f"Tu pedido fue cancelado: {reason}."
                if order.refund_status == "pending" and order.payment_method == "transfer":
                    body += (
                        " Para devolverte el dinero, captura tu cuenta bancaria "
                        "en el detalle del pedido."
                    )
            await send_to_user(
                db,
                order.user_id,
                title,
                body,
                {"type": "order_status", "order_id": str(order.id), "status": status},
                STATUS_STYLES.get(status),
            )
    except Exception:
        logger.exception("Push notification failed for order %s", order_id)


async def notify_new_order(order_id: str) -> None:
    """Notify the restaurant owner that a new order was placed."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order:
                return
            # El negocio no ve pedidos por transferencia hasta que el pago
            # esté confirmado. Los pedidos en efectivo sí se muestran al crear.
            if order.payment_method == "transfer" and order.payment_status != "approved":
                return
            # Los pedidos lejanos no se muestran al restaurante hasta que un
            # repartidor los acepte.
            if order.requires_courier_approval and not order.delivery_person_id:
                return
            resto_result = await db.execute(
                select(Restaurant).where(Restaurant.id == order.restaurant_id)
            )
            restaurant = resto_result.scalar_one_or_none()
            if not restaurant:
                return
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            items_count = sum(int(item.quantity or 0) for item in order.items) or 1
            total = float(order.total or 0)
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Nuevo pedido",
                    f"{restaurant.name}: {items_count} artículo(s) · ${total:.2f}",
                    {"type": "new_order", "order_id": str(order.id)},
                    "green",
                )
    except Exception:
        logger.exception("Push new-order notification failed for %s", order_id)


async def notify_new_reservation(reservation_id: str, deposit_pending: bool = False) -> None:
    """Avisa al restaurante que hay una nueva reservación."""
    try:
        async with async_session() as db:
            result = await db.execute(
                select(Reservation).where(Reservation.id == reservation_id)
            )
            reservation = result.scalar_one_or_none()
            if not reservation:
                return
            resto_result = await db.execute(
                select(Restaurant).where(Restaurant.id == reservation.restaurant_id)
            )
            restaurant = resto_result.scalar_one_or_none()
            if not restaurant:
                return
            user = await db.get(User, reservation.user_id)
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            when = reservation.reservation_at.strftime("%d/%m/%Y %H:%M")
            name = user.name if user else "Cliente"
            title = "Reservación con depósito pendiente" if deposit_pending else "Nueva reservación"
            body = f"{name}: {when} · {reservation.party_size} persona(s)"
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    title,
                    body,
                    {
                        "type": "restaurant_reservation",
                        "reservation_id": str(reservation.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "amber" if deposit_pending else "green",
                )
    except Exception:
        logger.exception("Push new-reservation notification failed for %s", reservation_id)


async def notify_reservation_status(reservation_id: str) -> None:
    """Avisa al cliente cuando cambia el estado de su reservación."""
    try:
        async with async_session() as db:
            result = await db.execute(
                select(Reservation).where(Reservation.id == reservation_id)
            )
            reservation = result.scalar_one_or_none()
            if not reservation:
                return
            title, body = RESERVATION_MESSAGES.get(
                reservation.status, ("Reservación actualizada", "Tu reservación cambió de estado.")
            )
            await send_to_user(
                db,
                reservation.user_id,
                title,
                body,
                {
                    "type": "reservation",
                    "reservation_id": str(reservation.id),
                    "status": reservation.status,
                },
                RESERVATION_STYLES.get(reservation.status),
            )
    except Exception:
        logger.exception("Push reservation status notification failed for %s", reservation_id)


def schedule_new_reservation(reservation_id: str, deposit_pending: bool = False) -> None:
    try:
        asyncio.create_task(notify_new_reservation(reservation_id, deposit_pending))
    except RuntimeError:
        logger.debug("No event loop for push notification")


LOCAL_TZ = ZoneInfo("America/Mexico_City")


def _appointment_when(appointment: Appointment) -> str:
    value = appointment.start_at
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(LOCAL_TZ).strftime("%d/%m %H:%M")


async def _appointment_context(db, appointment_id: str):
    appointment = await db.get(Appointment, uuid.UUID(str(appointment_id)))
    if not appointment:
        return None
    restaurant = await db.get(Restaurant, appointment.restaurant_id)
    service = await db.get(BusinessService, appointment.service_id) if appointment.service_id else None
    staff = await db.get(BusinessStaff, appointment.staff_id) if appointment.staff_id else None
    client = await db.get(User, appointment.client_user_id) if appointment.client_user_id else None
    return appointment, restaurant, service, staff, client


async def notify_appointment_paid(appointment_id: str) -> None:
    """Avisa al negocio y al equipo que una cita se pagó por transferencia."""
    try:
        async with async_session() as db:
            appointment = await db.get(Appointment, appointment_id)
            if not appointment or appointment.payment_status not in ("paid", "deposit_paid"):
                return
            restaurant = await db.get(Restaurant, appointment.restaurant_id)
            if not restaurant:
                return
            members = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members.scalars().all()}
            amount = float(appointment.online_amount or appointment.business_credit or 0)
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Cita pagada por transferencia",
                    f"{restaurant.name}: el cliente pagó ${amount:.2f} de su cita. Ya puedes verla como pagada.",
                    {
                        "type": "appointment_payment",
                        "appointment_id": str(appointment.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "green",
                )
    except Exception:
        logger.exception("Push appointment-paid notification failed for %s", appointment_id)


def schedule_appointment_paid(appointment_id: str) -> None:
    try:
        asyncio.create_task(notify_appointment_paid(str(appointment_id)))
    except RuntimeError:
        logger.debug("No event loop for push notification")


async def _notify_new_appointment(appointment_id: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _appointment_context(db, appointment_id)
            if not ctx:
                return
            appointment, restaurant, service, staff, client = ctx
            if not restaurant:
                return
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            when = _appointment_when(appointment)
            name = client.name if client else appointment.client_name
            service_name = service.name if service else "Servicio"
            staff_name = staff.name if staff else "por asignar"
            body = f"{name}: {service_name} · {when} · con {staff_name}"
            if appointment.service_address:
                body += f" · Domicilio: {appointment.service_address}"
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Nueva cita",
                    body,
                    {
                        "type": "restaurant_appointment",
                        "appointment_id": str(appointment.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "green",
                )
    except Exception:
        logger.exception("Push new-appointment notification failed for %s", appointment_id)


async def _notify_appointment_client_reminder(appointment_id: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _appointment_context(db, appointment_id)
            if not ctx:
                return
            appointment, restaurant, service, staff, client = ctx
            if not appointment.client_user_id:
                return
            service_name = service.name if service else "tu servicio"
            staff_name = staff.name if staff else "tu profesional"
            start = appointment.start_at
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            hour = start.astimezone(LOCAL_TZ).strftime("%H:%M")
            await send_to_user(
                db,
                appointment.client_user_id,
                "Tu cita es en 30 minutos",
                f"{service_name} con {staff_name} a las {hour}. ¡Te esperamos!",
                {
                    "type": "appointment_reminder",
                    "appointment_id": str(appointment.id),
                    "restaurant_id": str(restaurant.id) if restaurant else None,
                },
                "amber",
            )
    except Exception:
        logger.exception("Push client appointment reminder failed for %s", appointment_id)


async def _notify_appointment_business_now(appointment_id: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _appointment_context(db, appointment_id)
            if not ctx:
                return
            appointment, restaurant, service, staff, client = ctx
            if not restaurant:
                return
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            when = _appointment_when(appointment)
            name = client.name if client else appointment.client_name
            service_name = service.name if service else "Servicio"
            staff_name = staff.name if staff else "por asignar"
            body = f"{name}: {service_name} con {staff_name} · {when}"
            if appointment.service_address:
                body += f" · Domicilio: {appointment.service_address}"
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Cita ahora",
                    body,
                    {
                        "type": "restaurant_appointment_now",
                        "appointment_id": str(appointment.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "amber",
                )
    except Exception:
        logger.exception("Push business appointment reminder failed for %s", appointment_id)


async def _notify_appointment_status(appointment_id: str, event: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _appointment_context(db, appointment_id)
            if not ctx:
                return
            appointment, restaurant, service, staff, client = ctx
            if not appointment.client_user_id:
                return
            service_name = service.name if service else "Tu servicio"
            staff_name = staff.name if staff else "tu profesional"
            when = _appointment_when(appointment)
            if event == "cancelled":
                title = "Tu cita fue cancelada"
                refund = appointment.refund_amount or 0
                body = f"{service_name} · {when}."
                if refund > 0:
                    body += f" Reembolso registrado: ${refund:.2f}."
            elif event == "reassigned":
                title = "Tu cita cambió de profesional"
                body = f"{service_name} ahora con {staff_name} · {when}."
            else:
                title = "Tu cita fue actualizada"
                body = f"{service_name} con {staff_name} · {when}."
            await send_to_user(
                db,
                appointment.client_user_id,
                title,
                body,
                {
                    "type": "appointment_status",
                    "status": event,
                    "appointment_id": str(appointment.id),
                    "restaurant_id": str(restaurant.id) if restaurant else None,
                },
                "red" if event == "cancelled" else "green",
            )
    except Exception:
        logger.exception("Push appointment status notification failed for %s", appointment_id)


async def _notify_reassign_request(appointment_id: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _appointment_context(db, appointment_id)
            if not ctx:
                return
            appointment, restaurant, service, staff, client = ctx
            if not appointment.client_user_id:
                return
            service_name = service.name if service else "Tu servicio"
            staff_name = staff.name if staff else "el nuevo profesional"
            when = _appointment_when(appointment)
            await send_to_user(
                db,
                appointment.client_user_id,
                "Confirma el cambio de profesional",
                f"El negocio propone {service_name} con {staff_name} · {when}. Entra a Mis citas para aceptar o cancelar.",
                {
                    "type": "appointment_reassign",
                    "appointment_id": str(appointment.id),
                    "restaurant_id": str(restaurant.id) if restaurant else None,
                },
                "amber",
            )
    except Exception:
        logger.exception("Push reassign request failed for %s", appointment_id)


async def _notify_reassign_result(appointment_id: str, accepted: bool) -> None:
    try:
        async with async_session() as db:
            ctx = await _appointment_context(db, appointment_id)
            if not ctx:
                return
            appointment, restaurant, service, staff, client = ctx
            if not restaurant:
                return
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            when = _appointment_when(appointment)
            name = client.name if client else appointment.client_name
            service_name = service.name if service else "Servicio"
            staff_name = staff.name if staff else "el profesional"
            title = "El cliente aceptó el cambio" if accepted else "El cliente rechazó el cambio"
            body = f"{name}: {service_name} con {staff_name} · {when}"
            if not accepted:
                body += ". La cita se canceló y el horario quedó libre."
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    title,
                    body,
                    {
                        "type": "restaurant_appointment_reassign",
                        "appointment_id": str(appointment.id),
                        "restaurant_id": str(restaurant.id),
                        "accepted": accepted,
                    },
                    "green" if accepted else "red",
                )
    except Exception:
        logger.exception("Push reassign result failed for %s", appointment_id)


def schedule_new_appointment(appointment_id: str) -> None:
    try:
        asyncio.create_task(_notify_new_appointment(str(appointment_id)))
    except RuntimeError:
        logger.debug("No event loop for appointment push notification")


def schedule_appointment_client_reminder(appointment_id: str) -> None:
    try:
        asyncio.create_task(_notify_appointment_client_reminder(str(appointment_id)))
    except RuntimeError:
        logger.debug("No event loop for appointment reminder")


def schedule_appointment_business_now(appointment_id: str) -> None:
    try:
        asyncio.create_task(_notify_appointment_business_now(str(appointment_id)))
    except RuntimeError:
        logger.debug("No event loop for appointment reminder")


def schedule_appointment_status(appointment_id: str, event: str) -> None:
    try:
        asyncio.create_task(_notify_appointment_status(str(appointment_id), str(event)))
    except RuntimeError:
        logger.debug("No event loop for appointment status notification")


def schedule_reassign_request(appointment_id: str) -> None:
    try:
        asyncio.create_task(_notify_reassign_request(str(appointment_id)))
    except RuntimeError:
        logger.debug("No event loop for reassign request")


def schedule_reassign_result(appointment_id: str, accepted: bool) -> None:
    try:
        asyncio.create_task(_notify_reassign_result(str(appointment_id), bool(accepted)))
    except RuntimeError:
        logger.debug("No event loop for reassign result")


def _rental_summary(booking: RentalBooking) -> str:
    return ", ".join(
        f"{row.quantity} × {row.name}" for row in booking.items
    ) or "Renta"


def _lodging_when(booking: RentalBooking) -> str:
    start = booking.start_at
    end = booking.end_at
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    start = start.astimezone(LOCAL_TZ)
    end = end.astimezone(LOCAL_TZ)
    return f"{start.strftime('%d/%m')} al {end.strftime('%d/%m')}"


async def _rental_context(db, booking_id: str):
    booking = await db.get(RentalBooking, uuid.UUID(str(booking_id)))
    if not booking:
        return None
    restaurant = await db.get(Restaurant, booking.restaurant_id)
    client = await db.get(User, booking.client_user_id) if booking.client_user_id else None
    return booking, restaurant, client


async def _notify_new_rental(booking_id: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _rental_context(db, booking_id)
            if not ctx:
                return
            booking, restaurant, client = ctx
            if not restaurant:
                return
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            name = client.name if client else booking.client_name
            is_lodging = (booking.booking_kind or "rental") == "lodging"
            if is_lodging:
                guests = int(booking.adults or 1) + int(booking.children or 0)
                title = "Nueva reserva de alojamiento"
                body = (
                    f"{name}: {_rental_summary(booking)} · "
                    f"{_lodging_when(booking)} · {guests} huésped(es)"
                )
            else:
                title = "Nueva renta"
                body = f"{name}: {_rental_summary(booking)} · {_appointment_when(booking)} · {booking.address or 'En el salón'}"
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    title,
                    body,
                    {
                        "type": "restaurant_rental",
                        "kind": booking.booking_kind or "rental",
                        "booking_id": str(booking.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "green",
                )
    except Exception:
        logger.exception("Push new-rental notification failed for %s", booking_id)


async def _notify_rental_client_reminder(booking_id: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _rental_context(db, booking_id)
            if not ctx:
                return
            booking, restaurant, client = ctx
            if not booking.client_user_id:
                return
            start = booking.start_at
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            hour = start.astimezone(LOCAL_TZ).strftime("%H:%M")
            await send_to_user(
                db,
                booking.client_user_id,
                "Tu renta es en 30 minutos",
                f"{_rental_summary(booking)} a las {hour}. ¡Te esperamos!",
                {
                    "type": "rental_reminder",
                    "booking_id": str(booking.id),
                    "restaurant_id": str(restaurant.id) if restaurant else None,
                },
                "amber",
            )
    except Exception:
        logger.exception("Push rental client reminder failed for %s", booking_id)


async def _notify_rental_business_now(booking_id: str) -> None:
    try:
        async with async_session() as db:
            ctx = await _rental_context(db, booking_id)
            if not ctx:
                return
            booking, restaurant, client = ctx
            if not restaurant:
                return
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            name = client.name if client else booking.client_name
            body = f"{name}: {_rental_summary(booking)} · {_appointment_when(booking)} · {booking.address or 'En el salón'}"
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Renta ahora",
                    body,
                    {
                        "type": "restaurant_rental_now",
                        "booking_id": str(booking.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "amber",
                )
    except Exception:
        logger.exception("Push rental business reminder failed for %s", booking_id)


async def _notify_lodging_status(booking_id: str, event: str) -> None:
    messages = {
        "checkin": (
            "Llegada confirmada",
            "Registramos tu llegada a {place}. Que disfrutes tu estancia.",
            "Huésped en alojamiento",
            "{name} confirmó su llegada · {when}",
        ),
        "checked_out": (
            "Estancia finalizada",
            "Terminó tu estancia en {place}. Ya puedes calificarla desde Mis reservaciones.",
            "Check-out registrado",
            "{name} terminó su estancia · {when}",
        ),
        "cancelled": (
            "Reserva cancelada",
            "Tu reserva en {place} fue cancelada.",
            "Reserva cancelada",
            "{name} canceló su reserva · {when}",
        ),
        "no_show": (
            "Reserva marcada como no-show",
            "El alojamiento {place} registró que no llegaste a la reserva.",
            "No-show registrado",
            "{name} no se presentó · {when}",
        ),
    }
    if event not in messages:
        return
    client_title, client_body, business_title, business_body = messages[event]
    try:
        async with async_session() as db:
            ctx = await _rental_context(db, booking_id)
            if not ctx:
                return
            booking, restaurant, client = ctx
            if not restaurant:
                return
            place = restaurant.name
            when = _lodging_when(booking)
            name = client.name if client else booking.client_name
            if booking.client_user_id:
                await send_to_user(
                    db,
                    booking.client_user_id,
                    client_title,
                    client_body.format(place=place),
                    {
                        "type": f"lodging_{event}",
                        "booking_id": str(booking.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "blue" if event == "checked_out" else "amber",
                )
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members_result.scalars().all()}
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    business_title,
                    business_body.format(name=name, when=when),
                    {
                        "type": f"lodging_{event}",
                        "booking_id": str(booking.id),
                        "restaurant_id": str(restaurant.id),
                    },
                    "amber" if event == "no_show" else "green",
                )
    except Exception:
        logger.exception("Push lodging status notification failed for %s", booking_id)


def schedule_lodging_status(booking_id: str, event: str) -> None:
    try:
        asyncio.create_task(_notify_lodging_status(str(booking_id), str(event)))
    except RuntimeError:
        logger.debug("No event loop for lodging notification")


def schedule_new_rental(booking_id: str) -> None:
    try:
        asyncio.create_task(_notify_new_rental(str(booking_id)))
    except RuntimeError:
        logger.debug("No event loop for rental notification")


def schedule_rental_client_reminder(booking_id: str) -> None:
    try:
        asyncio.create_task(_notify_rental_client_reminder(str(booking_id)))
    except RuntimeError:
        logger.debug("No event loop for rental reminder")


def schedule_rental_business_now(booking_id: str) -> None:
    try:
        asyncio.create_task(_notify_rental_business_now(str(booking_id)))
    except RuntimeError:
        logger.debug("No event loop for rental reminder")


def schedule_reservation_status(reservation_id: str) -> None:
    try:
        asyncio.create_task(notify_reservation_status(reservation_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


STORE_REQUEST_MESSAGES = {
    "quoted": (
        "La tienda respondió",
        "Tu solicitud tiene precio. Confírmala para generar el pedido.",
    ),
    "rejected": (
        "Solicitud no disponible",
        "La tienda no pudo conseguir el producto solicitado.",
    ),
    "converted": (
        "Pedido creado",
        "Tu solicitud fue confirmada y ya se está preparando.",
    ),
    "cancelled": (
        "Solicitud cancelada",
        "La solicitud de producto fue cancelada.",
    ),
}

STORE_REQUEST_STYLES = {
    "quoted": "green",
    "rejected": "red",
    "converted": "green",
    "cancelled": "red",
}


async def notify_new_store_request(request_id: str) -> None:
    """Avisa a la tienda que recibió una solicitud de producto."""
    try:
        async with async_session() as db:
            request = await db.get(StoreRequest, uuid.UUID(request_id))
            if not request:
                return
            store = await db.get(Restaurant, request.store_id)
            if not store:
                return
            customer = await db.get(User, request.user_id)
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == store.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {store.owner_id, *members_result.scalars().all()}
            name = customer.name if customer else "Cliente"
            body = f"{name}: {request.description[:90]}"
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Nueva solicitud de producto",
                    body,
                    {
                        "type": "restaurant_store_request",
                        "request_id": str(request.id),
                        "store_id": str(store.id),
                    },
                    "amber",
                )
    except Exception:
        logger.exception("Push new store-request notification failed for %s", request_id)


async def notify_store_request_status(request_id: str) -> None:
    """Avisa al cliente cuando la tienda responde o cambia la solicitud."""
    try:
        async with async_session() as db:
            request = await db.get(StoreRequest, uuid.UUID(request_id))
            if not request:
                return
            title, body = STORE_REQUEST_MESSAGES.get(
                request.status,
                ("Solicitud actualizada", "Tu solicitud de producto cambió de estado."),
            )
            if request.status == "quoted" and request.quoted_price is not None:
                body = f"La tienda cotizó ${request.quoted_price:.2f}. Confirma para generar el pedido."
            await send_to_user(
                db,
                request.user_id,
                title,
                body,
                {
                    "type": "store_request",
                    "request_id": str(request.id),
                    "store_id": str(request.store_id),
                    "status": request.status,
                },
                STORE_REQUEST_STYLES.get(request.status),
            )
    except Exception:
        logger.exception("Push store-request status failed for %s", request_id)


def schedule_new_store_request(request_id: str) -> None:
    try:
        asyncio.create_task(notify_new_store_request(request_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_store_request_status(request_id: str) -> None:
    try:
        asyncio.create_task(notify_store_request_status(request_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


async def notify_mandado_fee_adjustment(mandado_id: str) -> None:
    try:
        async with async_session() as db:
            result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
            mandado = result.scalar_one_or_none()
            if not mandado:
                return
            amount = abs(float(mandado.fee_adjustment_amount or 0))
            await send_to_user(
                db,
                mandado.user_id,
                "Ajuste de envío del mandado",
                f"El envío real cambió. Revisa y autoriza ${amount:.2f} adicionales.",
                {
                    "type": "mandado_fee_adjustment",
                    "mandado_id": str(mandado.id),
                },
                "amber",
            )
    except Exception:
        logger.exception("Push mandado fee adjustment failed for %s", mandado_id)


def schedule_mandado_fee_adjustment(mandado_id: str) -> None:
    try:
        asyncio.create_task(notify_mandado_fee_adjustment(mandado_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


async def notify_new_mandado(mandado_id: str) -> None:
    """Notify every mandadero that a new mandado is available."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
            mandado = result.scalar_one_or_none()
            if not mandado or mandado.status != "pending":
                return
            dp_result = await db.execute(
                select(DeliveryPerson).where(DeliveryPerson.is_mandadero.is_(True))
            )
            for dp in dp_result.scalars().all():
                await send_to_user(
                    db,
                    dp.user_id,
                    "Nuevo mandado disponible",
                    (mandado.description or "Tienes un mandado disponible")[:120],
                    {"type": "new_mandado", "mandado_id": str(mandado.id)},
                )
    except Exception:
        logger.exception("Push new-mandado notification failed for %s", mandado_id)


async def notify_mandado_status(mandado_id: str, status: str) -> None:
    if status not in MANDADO_MESSAGES:
        return
    title, body = MANDADO_MESSAGES[status]
    try:
        async with async_session() as db:
            result = await db.execute(select(Mandado).where(Mandado.id == mandado_id))
            mandado = result.scalar_one_or_none()
            if not mandado:
                return
            await send_to_user(
                db,
                mandado.user_id,
                title,
                body,
                {"type": "mandado_status", "mandado_id": str(mandado.id), "status": status},
            )
    except Exception:
        logger.exception("Push mandado notification failed for %s", mandado_id)


async def notify_admin_phone_verification(verification_id: str) -> None:
    """Avisa a los administradores que un invitado espera su código manual."""
    try:
        async with async_session() as db:
            record = await db.get(PhoneVerification, uuid.UUID(verification_id))
            if record is None or record.status not in ("pending", "sent"):
                return
            guest = await db.get(User, record.user_id)
            name = guest.name if guest else "Invitado"
            admins = (
                await db.execute(
                    select(User).where(
                        User.is_superuser.is_(True),
                        User.is_active.is_(True),
                    )
                )
            ).scalars().all()
            for admin in admins:
                await send_to_user(
                    db,
                    admin.id,
                    "Código de WhatsApp pendiente",
                    f"{name} ({record.phone}) está esperando su código.",
                    {
                        "type": "phone_verification",
                        "verification_id": str(record.id),
                    },
                    "amber",
                )
    except Exception:
        logger.exception(
            "Push de verificación pendiente falló para %s", verification_id
        )


def schedule_admin_phone_verification(verification_id: str) -> None:
    try:
        asyncio.create_task(notify_admin_phone_verification(verification_id))
    except RuntimeError:
        logger.debug("No event loop for phone verification push")


async def notify_admin_payout_request(
    kind: str, name: str, amount, direction: str = "to_restaurant"
) -> None:
    """Avisa a los administradores que un negocio o repartidor pidió un pago."""
    try:
        async with async_session() as db:
            result = await db.execute(
                select(User).where(User.is_superuser.is_(True), User.is_active.is_(True))
            )
            admins = list(result.scalars().all())
            if not admins:
                return
            title = "Solicitud de pago"
            if kind == "courier" and direction == "to_platform":
                title = "Solicitud de entrega de efectivo"
                body = f"{name}: quiere entregar ${float(amount or 0):.2f} de su corte."
            elif kind == "courier":
                body = f"{name}: solicita el pago de su corte por ${float(amount or 0):.2f}."
            else:
                body = f"{name}: solicita el pago de su saldo por ${float(amount or 0):.2f}."
            for admin in admins:
                await send_to_user(
                    db, admin.id, title, body,
                    {"type": "payout_request", "kind": kind},
                    "amber",
                )
    except Exception:
        logger.exception("Push admin payout request notification failed")


def schedule_admin_payout_request(
    kind: str, name: str, amount, direction: str = "to_restaurant"
) -> None:
    try:
        asyncio.create_task(notify_admin_payout_request(kind, name, amount, direction))
    except RuntimeError:
        logger.debug("No event loop for push notification")


async def notify_admin_transfer_review(
    order_id: str, amount, customer_name: str, reason: str = ""
) -> None:
    """Avisa a los administradores que un pago por transferencia requiere revisión."""
    try:
        async with async_session() as db:
            admins = list((await db.execute(
                select(User).where(
                    User.is_superuser.is_(True),
                    User.is_active.is_(True),
                )
            )).scalars().all())
            if not admins:
                return
            short = str(order_id)[:8].upper()
            body = (
                f"Pedido #{short} por ${float(amount or 0):.2f} "
                f"de {customer_name or 'cliente'}."
            )
            if reason:
                body += f" {reason}"
            for admin in admins:
                await send_to_user(
                    db, admin.id, "Pago por confirmar", body,
                    {"type": "transfer_review", "order_id": str(order_id)},
                    "amber",
                )
    except Exception:
        logger.exception("Push admin transfer review notification failed")


def schedule_admin_transfer_review(
    order_id: str, amount, customer_name: str, reason: str = ""
) -> None:
    try:
        asyncio.create_task(
            notify_admin_transfer_review(order_id, amount, customer_name, reason)
        )
    except RuntimeError:
        logger.debug("No event loop for admin transfer review push")


async def notify_admin_transfer_failed(
    order_id: str,
    amount,
    customer_name: str,
    reason: str = "",
    charged: bool = True,
) -> None:
    """Avisa a los administradores que Banxico no confirmó una transferencia."""
    try:
        async with async_session() as db:
            admins = list((await db.execute(
                select(User).where(
                    User.is_superuser.is_(True),
                    User.is_active.is_(True),
                )
            )).scalars().all())
            if not admins:
                return
            short = str(order_id)[:8].upper()
            action = (
                "Se cargó al saldo del cliente."
                if charged
                else "El pedido se canceló sin cargo."
            )
            body = (
                f"Pedido #{short} por ${float(amount or 0):.2f} "
                f"de {customer_name or 'cliente'}. {action}"
            )
            if reason:
                body += f" Motivo: {reason}"
            for admin in admins:
                await send_to_user(
                    db, admin.id, "Transferencia no confirmada", body,
                    {"type": "transfer_failed", "order_id": str(order_id)},
                    "red",
                )
    except Exception:
        logger.exception("Push admin transfer failed notification failed")


async def notify_admin_duplicate_phone(new_user_id: str) -> None:
    """Avisa a los administradores que un teléfono se usó en otra cuenta."""
    try:
        from app.services.phone_service import normalize_phone

        async with async_session() as db:
            new_user = await db.get(User, new_user_id)
            if not new_user or not new_user.phone:
                return
            normalized = normalize_phone(new_user.phone)
            if len(normalized) < 10:
                return
            result = await db.execute(
                select(User).where(
                    User.is_active.is_(True),
                    User.id != new_user.id,
                    User.phone.is_not(None),
                )
            )
            others = [
                user
                for user in result.scalars().all()
                if normalize_phone(user.phone) == normalized
            ]
            if not others:
                return
            admins = list(
                (
                    await db.execute(
                        select(User).where(
                            User.is_superuser.is_(True),
                            User.is_active.is_(True),
                        )
                    )
                ).scalars().all()
            )
            if not admins:
                return
            existing = others[0]
            body = (
                f"{new_user.name} ({new_user.email}) registró el teléfono "
                f"{new_user.phone}, también usado por {existing.name} "
                f"({existing.email})."
            )
            for admin in admins:
                await send_to_user(
                    db,
                    admin.id,
                    "Teléfono repetido",
                    body,
                    {"type": "duplicate_phone", "user_id": str(new_user.id)},
                    "amber",
                )
    except Exception:
        logger.exception("Push duplicate phone notification failed")


def schedule_admin_duplicate_phone(new_user_id: str) -> None:
    try:
        asyncio.create_task(notify_admin_duplicate_phone(new_user_id))
    except RuntimeError:
        logger.debug("No event loop for duplicate phone notification")


async def notify_new_restaurant_registration(restaurant_id: str) -> None:
    """Avisa por push, panel y correo que hay un negocio esperando aprobación."""
    try:
        from html import escape

        from app.core.config import settings
        from app.services.email_service import send_email

        async with async_session() as db:
            result = await db.execute(select(Restaurant).where(Restaurant.id == restaurant_id))
            restaurant = result.scalar_one_or_none()
            if not restaurant:
                return
            owner = await db.get(User, restaurant.owner_id)
            admins = list((await db.execute(
                select(User).where(
                    User.is_superuser.is_(True),
                    User.is_active.is_(True),
                )
            )).scalars().all())

            subject = f"Nueva solicitud de negocio: {restaurant.name}"
            panel_url = f"{(settings.APP_URL or '').rstrip('/')}/web/admin/restaurants"
            text = (
                f"{restaurant.name} está esperando aprobación.\n\n"
                f"Responsable: {owner.name if owner else '—'}\n"
                f"Correo: {owner.email if owner else '—'}\n"
                f"Teléfono: {restaurant.phone or (owner.phone if owner else '—') or '—'}\n"
                f"Dirección: {restaurant.address}\n"
                f"Giro: {restaurant.cuisine or '—'}\n\n"
                f"Revisar: {panel_url}"
            )
            html = f"""
              <div style="font-family:Arial,sans-serif;max-width:620px;margin:auto;background:#fff;border-radius:12px;padding:24px;border:1px solid #e5e7eb">
                <h2 style="margin:0 0 8px;color:#1B2F6B">Nueva solicitud de negocio</h2>
                <p style="margin:0 0 16px;color:#475569">Un negocio está esperando aprobación en TuPedidoJR.</p>
                <table style="width:100%;font-size:14px;border-collapse:collapse">
                  <tr><td style="padding:6px 0;color:#64748b">Negocio</td><td style="padding:6px 0"><strong>{escape(restaurant.name)}</strong></td></tr>
                  <tr><td style="padding:6px 0;color:#64748b">Responsable</td><td style="padding:6px 0">{escape(owner.name if owner else '—')}</td></tr>
                  <tr><td style="padding:6px 0;color:#64748b">Correo</td><td style="padding:6px 0">{escape(owner.email if owner else '—')}</td></tr>
                  <tr><td style="padding:6px 0;color:#64748b">Teléfono</td><td style="padding:6px 0">{escape(restaurant.phone or (owner.phone if owner else '') or '—')}</td></tr>
                  <tr><td style="padding:6px 0;color:#64748b">Dirección</td><td style="padding:6px 0">{escape(restaurant.address)}</td></tr>
                  <tr><td style="padding:6px 0;color:#64748b">Giro</td><td style="padding:6px 0">{escape(restaurant.cuisine or '—')}</td></tr>
                </table>
                <p style="margin:22px 0 0">
                  <a href="{escape(panel_url)}" style="background:#1B2F6B;color:#fff;padding:11px 18px;border-radius:8px;text-decoration:none">Revisar solicitud</a>
                </p>
              </div>
            """
            for admin in admins:
                await send_to_user(
                    db,
                    admin.id,
                    "Nueva solicitud de negocio",
                    f"{restaurant.name} está esperando aprobación.",
                    {
                        "type": "restaurant_registration",
                        "restaurant_id": str(restaurant.id),
                    },
                )
                await send_email(db, admin.email, subject, html, text)
    except Exception:
        logger.exception("Notificación de solicitud de negocio falló para %s", restaurant_id)


async def notify_arrival(order_id: str) -> None:
    """El repartidor llegó a la ubicación del cliente."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order:
                return
            await send_to_user(
                db,
                order.user_id,
                "Tu pedido está cerca",
                "El repartidor está a pocos metros de tu ubicación.",
                {"type": "order_arrival", "order_id": str(order.id)},
                "green",
            )
    except Exception:
        logger.exception("Push arrival notification failed for %s", order_id)


async def notify_available_order(order_id: str, ready: bool = False) -> None:
    """Avisa a los repartidores disponibles que hay un pedido por tomar."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order:
                return
            resto = await db.execute(
                select(Restaurant).where(Restaurant.id == order.restaurant_id)
            )
            restaurant = resto.scalar_one_or_none()

            couriers = await db.execute(
                select(DeliveryPerson).where(DeliveryPerson.is_available.is_(True))
            )
            people = list(couriers.scalars().all())
            if not people:
                couriers = await db.execute(select(DeliveryPerson))
                people = list(couriers.scalars().all())

            title = "Pedido listo para recoger" if ready else "Pedido disponible"
            name = restaurant.name if restaurant else "Negocio"
            earnings = float(order.delivery_earnings or 0)
            body = f"{name} · ${earnings:.2f} por el reparto"
            for dp in people:
                await send_to_user(
                    db,
                    dp.user_id,
                    title,
                    body,
                    {"type": "available_order", "order_id": str(order.id)},
                    "red" if ready else "amber",
                )
    except Exception:
        logger.exception("Push available-order notification failed for %s", order_id)


async def notify_courier_assigned(order_id: str) -> None:
    """Confirma al repartidor que tomó el pedido y avisa al restaurante."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order or not order.delivery_person_id:
                return
            resto = await db.execute(
                select(Restaurant).where(Restaurant.id == order.restaurant_id)
            )
            restaurant = resto.scalar_one_or_none()
            name = restaurant.name if restaurant else "Negocio"
            dp = await db.get(DeliveryPerson, order.delivery_person_id)
            reserved = order.status in ("pending", "confirmed")
            if dp:
                await send_to_user(
                    db,
                    dp.user_id,
                    "Pedido reservado" if reserved else "Pedido asignado",
                    (
                        f"{name}: apartaste este pedido lejano. El negocio todavía "
                        "debe confirmarlo; te avisaremos cuando puedas recogerlo."
                        if reserved
                        else f"{name}: espera a que el negocio termine de prepararlo. "
                        "Te avisaremos cuando esté listo."
                    ),
                    {"type": "assigned_order", "order_id": str(order.id)},
                    "green",
                )
            if not restaurant:
                return
            members = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members.scalars().all()}
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Nuevo pedido con repartidor" if reserved else "Repartidor asignado",
                    (
                        f"{name}: un repartidor aceptó este pedido lejano. "
                        "Confírmalo para comenzar a prepararlo."
                        if reserved
                        else f"{name}: un repartidor aceptó el pedido. Ya puedes prepararlo."
                    ),
                    {"type": "new_order", "order_id": str(order.id)},
                    "green",
                )
            await send_to_user(
                db,
                order.user_id,
                "Repartidor reservado" if reserved else "Repartidor asignado",
                (
                    "Un repartidor reservó tu pedido. El negocio lo confirmará "
                    "y te avisaremos cuando vaya en camino."
                    if reserved
                    else "Un repartidor aceptó tu pedido y va por él. "
                    "Te avisaremos cuando esté en camino."
                ),
                {
                    "type": "order_status",
                    "order_id": str(order.id),
                    "status": "assigned",
                },
                "green",
            )
    except Exception:
        logger.exception("Push courier-assigned notification failed for %s", order_id)


async def notify_courier_order_ready(order_id: str) -> None:
    """Avisa al repartidor asignado que el pedido ya está listo para recoger."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order or not order.delivery_person_id:
                return
            dp = await db.get(DeliveryPerson, order.delivery_person_id)
            if not dp:
                return
            resto = await db.execute(
                select(Restaurant).where(Restaurant.id == order.restaurant_id)
            )
            restaurant = resto.scalar_one_or_none()
            name = restaurant.name if restaurant else "Negocio"
            await send_to_user(
                db,
                dp.user_id,
                "Pedido listo para recoger",
                f"{name}: el pedido #${str(order.id)[:8]} ya está listo.",
                {"type": "assigned_order", "order_id": str(order.id)},
                "red",
            )
    except Exception:
        logger.exception("Push courier-ready notification failed for %s", order_id)


async def notify_courier_preparing(order_id: str) -> None:
    """Avisa al repartidor asignado que el negocio confirmó y prepara el pedido."""
    try:
        async with async_session() as db:
            result = await db.execute(select(Order).where(Order.id == order_id))
            order = result.scalar_one_or_none()
            if not order or not order.delivery_person_id:
                return
            dp = await db.get(DeliveryPerson, order.delivery_person_id)
            if not dp:
                return
            resto = await db.execute(
                select(Restaurant).where(Restaurant.id == order.restaurant_id)
            )
            restaurant = resto.scalar_one_or_none()
            name = restaurant.name if restaurant else "Negocio"
            await send_to_user(
                db,
                dp.user_id,
                "Pedido en preparación",
                f"{name}: el negocio confirmó el pedido y ya lo está preparando.",
                {"type": "assigned_order", "order_id": str(order.id)},
                "amber",
            )
    except Exception:
        logger.exception("Push courier-preparing notification failed for %s", order_id)


async def notify_order_price_update(order_id: str) -> None:
    """Avisa al cliente que el negocio capturó el precio de su pedido."""
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            await send_to_user(
                db,
                order.user_id,
                "Precio actualizado",
                f"El negocio capturó el precio. Total del pedido: ${order.total:.2f}.",
                {"type": "order_price_update", "order_id": str(order.id)},
                STATUS_STYLES.get(order.status),
            )
    except Exception:
        logger.exception("Push price-update notification failed for %s", order_id)


def schedule_order_price_update(order_id: str) -> None:
    try:
        asyncio.create_task(notify_order_price_update(order_id))
    except RuntimeError:
        logger.debug("No event loop for price-update notification")


def schedule_order_status(order_id: str, status: str) -> None:
    try:
        asyncio.create_task(notify_order_status(order_id, status))
    except RuntimeError:
        logger.debug("No event loop for push notification")
    try:
        from app.services.beka_service import schedule_beka_order_webhook

        schedule_beka_order_webhook(order_id)
    except Exception:
        logger.debug("No se pudo programar el webhook BEKA")


def schedule_available_order(order_id: str, ready: bool = False) -> None:
    try:
        asyncio.create_task(notify_available_order(order_id, ready))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_courier_assigned(order_id: str) -> None:
    try:
        asyncio.create_task(notify_courier_assigned(order_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_courier_ready(order_id: str) -> None:
    try:
        asyncio.create_task(notify_courier_order_ready(order_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_courier_preparing(order_id: str) -> None:
    try:
        asyncio.create_task(notify_courier_preparing(order_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_arrival(order_id: str) -> None:
    try:
        asyncio.create_task(notify_arrival(order_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_new_order(order_id: str) -> None:
    try:
        asyncio.create_task(notify_new_order(order_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


async def notify_order_release(order_id: str) -> None:
    """Avisa al negocio y a los repartidores que el pedido ya está pagado."""
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            if order.payment_method == "transfer" and order.payment_status != "approved":
                return
            needs_courier = bool(
                order.requires_courier_approval and not order.delivery_person_id
            )
            needs_schedule_approval = bool(
                order.scheduled_outside_hours
                and order.scheduled_approval_status == "pending"
            )
        await notify_new_order(order_id)
        if needs_courier:
            await notify_available_order(order_id, False)
        if needs_schedule_approval:
            await notify_scheduled_outside_hours(order_id)
    except Exception:
        logger.exception("Order release notification failed for %s", order_id)


def schedule_order_release(order_id: str) -> None:
    try:
        asyncio.create_task(notify_order_release(order_id))
    except RuntimeError:
        logger.debug("No event loop for order release notification")


async def _send_customer_order_message(
    db,
    order: Order,
    title: str,
    message: str,
    *,
    data: dict | None = None,
    style: str = "amber",
) -> None:
    await send_to_user(
        db,
        order.user_id,
        title,
        message,
        data or {"type": "order_status", "order_id": str(order.id)},
        style,
    )
    customer = await db.get(User, order.user_id)
    if not customer or customer.is_guest or not customer.email:
        return
    try:
        from app.services.email_service import send_email

        await send_email(
            db,
            customer.email,
            title,
            f"<p>{message}</p><p>Pedido #{str(order.id)[:8].upper()}</p>",
            message,
        )
    except Exception:
        logger.exception("No se pudo enviar correo de pedido %s", order.id)


async def notify_no_courier_wait(order_id: str) -> None:
    """Avisa al cliente que el pedido espera repartidor."""
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order or not order.no_courier_hold:
                return
            from app.services.order_service import get_int_setting

            wait_min = await get_int_setting(db, "NO_COURIER_WAIT_MIN", 30)
            await _send_customer_order_message(
                db,
                order,
                "Buscando repartidor",
                (
                    f"No hay repartidores disponibles ahora. Estamos buscando uno "
                    f"para tu pedido; puedes esperar hasta {wait_min} minutos o "
                    "recogerlo en el negocio."
                ),
            )
    except Exception:
        logger.exception("No se pudo avisar al cliente sin repartidor")


def schedule_no_courier_wait(order_id: str) -> None:
    try:
        asyncio.create_task(notify_no_courier_wait(order_id))
    except RuntimeError:
        logger.debug("No event loop for no-courier customer notification")


async def notify_admin_no_courier_hold(order_id: str) -> None:
    """Avisa de inmediato que un pedido nuevo quedó retenido sin repartidor."""
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order or not order.no_courier_hold:
                return
            admins = (
                await db.execute(
                    select(User).where(
                        User.is_superuser.is_(True),
                        User.is_active.is_(True),
                    )
                )
            ).scalars().all()
            short = str(order.id)[:8].upper()
            for admin in admins:
                await send_to_user(
                    db,
                    admin.id,
                    "Pedido sin repartidor",
                    (
                        f"Nuevo pedido #{short} sin repartidor disponible. "
                        "Está retenido; asigna uno o entrégalo tú."
                    ),
                    {"type": "no_courier", "order_id": str(order.id)},
                    "red",
                )
    except Exception:
        logger.exception("No se pudo avisar del pedido retenido sin repartidor")


def schedule_admin_no_courier_hold(order_id: str) -> None:
    try:
        asyncio.create_task(notify_admin_no_courier_hold(order_id))
    except RuntimeError:
        logger.debug("No event loop for no-courier hold notification")


async def notify_admin_no_courier(order_id: str, minutes: int) -> None:
    """Avisa a los superusuarios que un pedido lleva mucho sin repartidor."""
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            admins = list(
                (
                    await db.execute(
                        select(User).where(
                            User.is_superuser.is_(True),
                            User.is_active.is_(True),
                        )
                    )
                ).scalars().all()
            )
            short = str(order.id)[:8].upper()
            body = (
                f"Pedido #{short} sin repartidor por {minutes} minutos. "
                "Puedes asignar un repartidor o entregarlo tú."
            )
            for admin in admins:
                await send_to_user(
                    db,
                    admin.id,
                    "Pedido sin repartidor",
                    body,
                    {"type": "no_courier", "order_id": str(order.id)},
                    "red",
                )
    except Exception:
        logger.exception("No se pudo avisar al admin sin repartidor")


def schedule_admin_no_courier(order_id: str, minutes: int) -> None:
    try:
        asyncio.create_task(notify_admin_no_courier(order_id, minutes))
    except RuntimeError:
        logger.debug("No event loop for admin no-courier notification")


async def notify_near_closing_order(order_id: str) -> None:
    """Avisa al negocio que el pedido está cerca del cierre."""
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order or not order.near_closing:
                return
            restaurant = await db.get(Restaurant, order.restaurant_id)
            if not restaurant:
                return
            members = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members.scalars().all()}
            short = str(order.id)[:8].upper()
            body = (
                f"Pedido #{short} cerca del cierre. "
                "Confirma si aún lo aceptas; si no respondes en 10 minutos "
                "se cancelará."
            )
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    "Pedido cerca del cierre",
                    body,
                    {"type": "near_closing", "order_id": str(order.id)},
                    "amber",
                )
    except Exception:
        logger.exception("No se pudo avisar al negocio del cierre")


def schedule_near_closing_order(order_id: str) -> None:
    try:
        asyncio.create_task(notify_near_closing_order(order_id))
    except RuntimeError:
        logger.debug("No event loop for near-closing notification")


async def notify_customer_near_closing_cancelled(order_id: str) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            refund = (
                " Si pagaste por transferencia, el reembolso se procesará el "
                "siguiente día hábil."
                if order.payment_method == "transfer"
                else ""
            )
            await _send_customer_order_message(
                db,
                order,
                "Pedido cancelado",
                (
                    "El negocio no aceptó el pedido porque estaba por cerrar."
                    + refund
                ),
                data={"type": "near_closing_cancelled", "order_id": str(order.id)},
                style="red",
            )
    except Exception:
        logger.exception("No se pudo avisar al cliente de la cancelación")


def schedule_customer_near_closing_cancelled(order_id: str) -> None:
    try:
        asyncio.create_task(notify_customer_near_closing_cancelled(order_id))
    except RuntimeError:
        logger.debug("No event loop for near-closing cancellation")


async def notify_customer_no_courier_decision(order_id: str) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            await _send_customer_order_message(
                db,
                order,
                "Tiempo de espera terminado",
                (
                    "No apareció un repartidor en el tiempo de espera. "
                    "Puedes recoger el pedido en el negocio o cancelarlo."
                ),
                data={"type": "no_courier_decision", "order_id": str(order.id)},
                style="red",
            )
    except Exception:
        logger.exception("No se pudo avisar al cliente la decisión")


def schedule_customer_no_courier_decision(order_id: str) -> None:
    try:
        asyncio.create_task(notify_customer_no_courier_decision(order_id))
    except RuntimeError:
        logger.debug("No event loop for no-courier decision notification")


async def _restaurant_user_ids(db, restaurant_id) -> set:
    restaurant = await db.get(Restaurant, restaurant_id)
    if not restaurant:
        return set()
    members = await db.execute(
        select(RestaurantUser.user_id).where(
            RestaurantUser.restaurant_id == restaurant.id,
            RestaurantUser.is_active.is_(True),
            RestaurantUser.role.in_(ORDER_ROLES),
        )
    )
    return {restaurant.owner_id, *members.scalars().all()}


async def notify_scheduled_outside_hours(order_id: str) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order or not order.scheduled_for:
                return
            short = str(order.id)[:8].upper()
            when = order.scheduled_for.astimezone(
                ZoneInfo("America/Mexico_City")
            ).strftime("%d/%m %H:%M")
            body = (
                f"Pedido #{short} programado para {when}, fuera de tu horario. "
                "Confirma si lo aceptas o recházalo."
            )
            for user_id in await _restaurant_user_ids(db, order.restaurant_id):
                await send_to_user(
                    db,
                    user_id,
                    "Pedido programado fuera de horario",
                    body,
                    {"type": "scheduled_outside_hours", "order_id": str(order.id)},
                    "amber",
                )
    except Exception:
        logger.exception("No se pudo avisar del pedido fuera de horario")


def schedule_scheduled_outside_hours(order_id: str) -> None:
    try:
        asyncio.create_task(notify_scheduled_outside_hours(order_id))
    except RuntimeError:
        logger.debug("No event loop for scheduled outside-hours notification")


async def notify_scheduled_reminder(order_id: str, minutes: int) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order or not order.scheduled_for:
                return
            short = str(order.id)[:8].upper()
            when = order.scheduled_for.astimezone(
                ZoneInfo("America/Mexico_City")
            ).strftime("%d/%m %H:%M")
            body = (
                f"Pedido #{short} programado para {when}. "
                f"Falta{'n' if minutes != 1 else ''} {minutes} minuto(s); "
                "prepáralo a tiempo."
            )
            for user_id in await _restaurant_user_ids(db, order.restaurant_id):
                await send_to_user(
                    db,
                    user_id,
                    "Pedido programado",
                    body,
                    {"type": "scheduled_reminder", "order_id": str(order.id)},
                    "amber",
                )
    except Exception:
        logger.exception("No se pudo enviar el recordatorio programado")


def schedule_scheduled_reminder(order_id: str, minutes: int) -> None:
    try:
        asyncio.create_task(notify_scheduled_reminder(order_id, minutes))
    except RuntimeError:
        logger.debug("No event loop for scheduled reminder")


async def notify_customer_early_prep(order_id: str) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            when = order.scheduled_for.astimezone(
                ZoneInfo("America/Mexico_City")
            ).strftime("%d/%m %H:%M") if order.scheduled_for else ""
            await _send_customer_order_message(
                db,
                order,
                "Pedido programado en preparación",
                (
                    f"El negocio comenzó a preparar tu pedido programado"
                    f"{f' para {when}' if when else ''}."
                ),
                data={"type": "scheduled_prep", "order_id": str(order.id)},
                style="green",
            )
    except Exception:
        logger.exception("No se pudo avisar de la preparación anticipada")


def schedule_customer_early_prep(order_id: str) -> None:
    try:
        asyncio.create_task(notify_customer_early_prep(order_id))
    except RuntimeError:
        logger.debug("No event loop for early prep notification")


async def notify_business_courier_support_waiting(
    order_id: str, minutes: int
) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            short = str(order.id)[:8].upper()
            body = (
                f"Pedido #{short} con apoyo de TuPedidoJR sigue sin repartidor "
                f"después de {minutes} minutos. Te avisaremos cuando alguien lo acepte."
            )
            for user_id in await _restaurant_user_ids(db, order.restaurant_id):
                await send_to_user(
                    db,
                    user_id,
                    "Apoyo de reparto sin asignar",
                    body,
                    {"type": "courier_support_waiting", "order_id": str(order.id)},
                    "amber",
                )
    except Exception:
        logger.exception("No se pudo avisar del apoyo sin repartidor")


def schedule_business_courier_support_waiting(
    order_id: str, minutes: int
) -> None:
    try:
        asyncio.create_task(
            notify_business_courier_support_waiting(order_id, minutes)
        )
    except RuntimeError:
        logger.debug("No event loop for courier support waiting notification")


async def notify_customer_scheduled_rejected(order_id: str) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            refund = (
                " Si pagaste por transferencia, el reembolso se procesará el "
                "siguiente día hábil."
                if order.payment_method == "transfer"
                else ""
            )
            await _send_customer_order_message(
                db,
                order,
                "Pedido programado no aceptado",
                (
                    "El negocio no aceptó tu pedido programado fuera de horario."
                    + refund
                ),
                data={"type": "scheduled_rejected", "order_id": str(order.id)},
                style="red",
            )
    except Exception:
        logger.exception("No se pudo avisar del programado rechazado")


def schedule_customer_scheduled_rejected(order_id: str) -> None:
    try:
        asyncio.create_task(notify_customer_scheduled_rejected(order_id))
    except RuntimeError:
        logger.debug("No event loop for scheduled rejected notification")


async def notify_customer_scheduled_approved(order_id: str) -> None:
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            await _send_customer_order_message(
                db,
                order,
                "Pedido programado aceptado",
                (
                    "El negocio aceptó tu pedido programado fuera de horario. "
                    "Te avisaremos cuando esté en preparación."
                ),
                data={"type": "scheduled_approved", "order_id": str(order.id)},
                style="green",
            )
    except Exception:
        logger.exception("No se pudo avisar del programado aceptado")


def schedule_customer_scheduled_approved(order_id: str) -> None:
    try:
        asyncio.create_task(notify_customer_scheduled_approved(order_id))
    except RuntimeError:
        logger.debug("No event loop for scheduled approved notification")


def schedule_new_restaurant_registration(restaurant_id: str) -> None:
    try:
        asyncio.create_task(notify_new_restaurant_registration(restaurant_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_new_mandado(mandado_id: str) -> None:
    try:
        asyncio.create_task(notify_new_mandado(mandado_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_mandado_status(mandado_id: str, status: str) -> None:
    try:
        asyncio.create_task(notify_mandado_status(mandado_id, status))
    except RuntimeError:
        logger.debug("No event loop for push notification")


SHIPMENT_MESSAGES = {
    "accepted": ("Repartidor asignado", "Un repartidor aceptó el envío."),
    "picked_up": ("Paquete en camino", "El repartidor ya recogió el paquete."),
    "delivered": ("Envío entregado", "El paquete fue entregado."),
    "failed": ("Envío no entregado", "No se pudo entregar el paquete."),
    "cancelled": ("Envío cancelado", "El envío fue cancelado."),
}


async def notify_new_shipment(shipment_id: str) -> None:
    """Avisa a los repartidores disponibles que hay un envío de negocio."""
    try:
        async with async_session() as db:
            shipment = await db.get(Shipment, uuid.UUID(shipment_id))
            if not shipment or shipment.status != "pending":
                return
            dp_result = await db.execute(
                select(DeliveryPerson).where(DeliveryPerson.is_available.is_(True))
            )
            body = (
                f"{shipment.package_description[:80]} · "
                f"Envío ${shipment.delivery_fee:.2f}"
            )
            for dp in dp_result.scalars().all():
                await send_to_user(
                    db,
                    dp.user_id,
                    "Nuevo envío disponible",
                    body,
                    {"type": "new_shipment", "shipment_id": str(shipment.id)},
                    "green",
                )
    except Exception:
        logger.exception("Push new shipment notification failed for %s", shipment_id)


async def notify_shipment_status(shipment_id: str, status: str) -> None:
    """Avisa al negocio cuando su envío cambia de estado."""
    try:
        async with async_session() as db:
            shipment = await db.get(Shipment, uuid.UUID(shipment_id))
            if not shipment:
                return
            store = await db.get(Restaurant, shipment.store_id)
            if not store:
                return
            members_result = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == store.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(ORDER_ROLES),
                )
            )
            user_ids = {store.owner_id, *members_result.scalars().all()}
            title, body = SHIPMENT_MESSAGES.get(
                status, ("Envío actualizado", "Tu envío cambió de estado.")
            )
            body = f"{shipment.recipient_name}: {body}"
            style = {"delivered": "green", "failed": "red", "cancelled": "red"}.get(status)
            for user_id in user_ids:
                await send_to_user(
                    db,
                    user_id,
                    title,
                    body,
                    {
                        "type": "shipment_status",
                        "shipment_id": str(shipment.id),
                        "status": status,
                    },
                    style,
                )
    except Exception:
        logger.exception("Push shipment status failed for %s", shipment_id)


def schedule_new_shipment(shipment_id: str) -> None:
    try:
        asyncio.create_task(notify_new_shipment(shipment_id))
    except RuntimeError:
        logger.debug("No event loop for push notification")


def schedule_shipment_status(shipment_id: str, status: str) -> None:
    try:
        asyncio.create_task(notify_shipment_status(shipment_id, status))
    except RuntimeError:
        logger.debug("No event loop for push notification")


async def bootstrap_push_settings() -> None:
    """Carga FCM desde variables de entorno en un despliegue nuevo.

    Solo escribe valores que todavía no existan en la base, para no pisar
    cambios hechos desde /web/admin/push.
    """
    service_account_raw = (os.getenv("FCM_SERVICE_ACCOUNT_JSON") or "").strip()
    android_raw = (os.getenv("PUSH_ANDROID_CONFIG_JSON") or "").strip()
    web_raw = (os.getenv("PUSH_WEB_CONFIG_JSON") or "").strip()
    vapid_raw = (os.getenv("PUSH_VAPID_KEY") or "").strip()
    enabled_raw = (os.getenv("PUSH_ENABLED") or "").strip().lower()

    if not any((service_account_raw, android_raw, web_raw, vapid_raw, enabled_raw)):
        return

    try:
        async with async_session() as db:
            if service_account_raw and not await get_setting(db, FCM_SERVICE_ACCOUNT_JSON):
                parsed = _load_json(service_account_raw)
                if parsed and all(parsed.get(key) for key in ("client_email", "private_key", "project_id")):
                    await set_setting(
                        db,
                        FCM_SERVICE_ACCOUNT_JSON,
                        json.dumps(parsed),
                        "Firebase service account (privado)",
                    )
                    logger.info("FCM: service account cargada desde variables de entorno")
                else:
                    logger.warning("FCM: FCM_SERVICE_ACCOUNT_JSON no tiene los campos requeridos")

            if android_raw and not await get_setting(db, FCM_ANDROID_CONFIG_JSON):
                parsed = _load_json(android_raw)
                if parsed:
                    await set_setting(
                        db,
                        FCM_ANDROID_CONFIG_JSON,
                        json.dumps(parsed),
                        "Firebase Android client config (público, para APK)",
                    )
                    logger.info("FCM: configuración Android cargada desde variables de entorno")

            if web_raw and not await get_setting(db, FCM_WEB_CONFIG_JSON):
                parsed = _load_json(web_raw)
                if parsed:
                    await set_setting(
                        db,
                        FCM_WEB_CONFIG_JSON,
                        json.dumps(parsed),
                        "Firebase web config (público, para PWA)",
                    )
                    logger.info("FCM: configuración web cargada desde variables de entorno")

            if vapid_raw and not await get_setting(db, FCM_VAPID_KEY):
                await set_setting(
                    db,
                    FCM_VAPID_KEY,
                    vapid_raw,
                    "VAPID key pública para PWA",
                )
                logger.info("FCM: VAPID cargada desde variables de entorno")

            await db.flush()
            current_enabled = await get_setting(db, PUSH_ENABLED)
            if not current_enabled:
                if enabled_raw in ("1", "true", "yes", "si", "sí"):
                    if await get_setting(db, FCM_SERVICE_ACCOUNT_JSON):
                        await set_setting(
                            db,
                            PUSH_ENABLED,
                            "true",
                            "Activa o desactiva las notificaciones push",
                        )
                        logger.info("FCM: push activado desde variables de entorno")
                    else:
                        logger.warning("FCM: PUSH_ENABLED=true pero falta la service account")
                elif enabled_raw in ("0", "false", "no"):
                    await set_setting(
                        db,
                        PUSH_ENABLED,
                        "false",
                        "Activa o desactiva las notificaciones push",
                    )
            await db.commit()
    except Exception:
        logger.exception("FCM: no se pudo inicializar desde variables de entorno")



def _review_author_name(name: str | None) -> str:
    parts = str(name or "").strip().split()
    if not parts:
        return "Un cliente"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


async def notify_business_review(review_id: str, source: str = "order") -> None:
    """Avisa al negocio de una resena nueva; destaca las bajas (3 estrellas o menos)."""
    try:
        async with async_session() as db:
            if source == "lodging":
                review = await db.get(LodgingReview, review_id)
            else:
                review = await db.get(Review, review_id)
            if not review or not review.restaurant_id:
                return
            restaurant = await db.get(Restaurant, review.restaurant_id)
            if not restaurant:
                return
            rating = int(review.rating or 0)
            if source == "lodging":
                booking = await db.get(RentalBooking, review.booking_id)
                author = _review_author_name(booking.client_name if booking else None)
            else:
                author_name = await db.scalar(
                    select(User.name).where(User.id == review.user_id)
                )
                author = _review_author_name(author_name)
            members = await db.execute(
                select(RestaurantUser.user_id).where(
                    RestaurantUser.restaurant_id == restaurant.id,
                    RestaurantUser.is_active.is_(True),
                    RestaurantUser.role.in_(MANAGE_ROLES),
                )
            )
            user_ids = {restaurant.owner_id, *members.scalars().all()}
            comment = " ".join(str(review.comment or "").split())
            if len(comment) > 90:
                comment = comment[:90].rstrip() + "…"
            if rating <= 2:
                title = f"Reseña baja ({rating}★) · {restaurant.name}"
                style = "red"
            elif rating == 3:
                title = f"Reseña de 3★ · {restaurant.name}"
                style = "amber"
            else:
                title = f"Nueva reseña ({rating}★) · {restaurant.name}"
                style = "green"
            body = (
                f"{author}: {comment}"
                if comment
                else f"{author} calificó sin dejar comentario."
            )
            url = f"/web/restaurants/{restaurant.id}#reviewsSection"
            data = {
                "type": "business_review",
                "review_id": str(review.id),
                "restaurant_id": str(restaurant.id),
                "rating": str(rating),
                "url": url,
            }
            for user_id in user_ids:
                if user_id:
                    await send_to_user(db, user_id, title, body, data, style)
    except Exception:
        logger.exception("Push business-review notification failed for %s", review_id)


def schedule_business_review(review_id: str, source: str = "order") -> None:
    try:
        asyncio.create_task(notify_business_review(review_id, source))
    except RuntimeError:
        logger.debug("No event loop for push notification")


async def notify_courier_reassigned(
    order_id: str, old_courier_id: str, new_courier_id: str
) -> None:
    """Avisa al repartidor anterior, al nuevo y al cliente del cambio."""
    try:
        async with async_session() as db:
            order = await db.get(Order, order_id)
            if not order:
                return
            restaurant = await db.get(Restaurant, order.restaurant_id)
            business_name = restaurant.name if restaurant else "el negocio"
            if order.parent_order_id:
                label = f"pedido múltiple #{str(order.parent_order_id)[:8]}"
            else:
                label = f"pedido #{str(order.id)[:8]}"
            old_dp = await db.get(DeliveryPerson, old_courier_id)
            if old_dp:
                await send_to_user(
                    db,
                    old_dp.user_id,
                    "Pedido reasignado",
                    f"El {label} de {business_name} fue asignado a otro repartidor.",
                    {
                        "type": "assigned_order",
                        "order_id": str(order.id),
                        "status": order.status,
                    },
                    "amber",
                )
            new_dp = await db.get(DeliveryPerson, new_courier_id)
            if new_dp:
                await send_to_user(
                    db,
                    new_dp.user_id,
                    "Pedido asignado",
                    f"Se te asignó el {label} de {business_name}. Revisa su estado en Mis repartos.",
                    {
                        "type": "assigned_order",
                        "order_id": str(order.id),
                        "status": order.status,
                    },
                    "green",
                )
            await send_to_user(
                db,
                order.user_id,
                "Nuevo repartidor asignado",
                f"Tu {label} ahora lo entregará otro repartidor.",
                {
                    "type": "order_status",
                    "order_id": str(order.id),
                    "status": order.status,
                },
                "amber",
            )
    except Exception:
        logger.exception("Push courier-reassigned failed for %s", order_id)


def schedule_courier_reassigned(
    order_id: str, old_courier_id: str, new_courier_id: str
) -> None:
    try:
        asyncio.create_task(
            notify_courier_reassigned(order_id, old_courier_id, new_courier_id)
        )
    except RuntimeError:
        logger.debug("No event loop for push notification")
