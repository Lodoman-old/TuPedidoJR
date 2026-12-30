"""Friendly business settings API for the superuser panel.

The generic key/value table still exists (and is editable in sqladmin), but
this endpoint exposes curated, validated settings so the operator does not
have to remember internal key names.
"""
from decimal import Decimal, InvalidOperation

import clabe
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superuser
from app.db.session import get_db
from app.models.setting import Setting
from app.models.user import User
from app.services.audit_service import log_action
from app.services import settings_cache, storage_service

router = APIRouter()


def _clabe_checksum_ok(value: str) -> bool:
    if len(value) != 18 or not value.isdigit():
        return False
    weights = [3, 7, 1] * 6
    total = sum(int(d) * weights[i] for i, d in enumerate(value[:17]))
    expected = (10 - (total % 10)) % 10
    return expected == int(value[17])

# key -> (group, label, description, type, default, options)
KNOWN_SETTINGS: dict[str, dict] = {
    "APP_COMMISSION_PERCENTAGE": {
        "group": "Comisiones", "label": "Comisión de la plataforma",
        "description": "Porcentaje que absorbe el negocio de cada pedido.",
        "type": "percent", "default": "15.0",
    },
    "APP_FLAT_USAGE_FEE": {
        "group": "Comisiones", "label": "Cuota fija por pedido",
        "description": "Cuota fija que paga el cliente por usar la plataforma.",
        "type": "money", "default": "5.0",
    },
    "APP_GUEST_SERVICE_FEE": {
        "group": "Comisiones", "label": "Cargo extra para invitados",
        "description": "Monto adicional al costo por servicio cuando el cliente no está registrado.",
        "type": "money", "default": "1.0",
    },
    "APP_FIXED_RESTAURANT_FEE": {
        "group": "Comisiones", "label": "Cuota fija del negocio",
        "description": "Monto fijo por pedido que se descuenta al negocio cuando trabaja con cuota fija.",
        "type": "money", "default": "5.0",
    },
    "LODGING_CLIENT_FEE": {
        "group": "Alojamiento", "label": "Cuota al cliente por reserva",
        "description": "Cuota fija que paga el cliente por reservar un hotel, casa o cabaña.",
        "type": "money", "default": "10.0",
    },
    "LODGING_BUSINESS_FEE": {
        "group": "Alojamiento", "label": "Cuota al negocio por reserva",
        "description": "Cuota fija que se descuenta al negocio por cada reserva de alojamiento.",
        "type": "money", "default": "5.0",
    },
    "LODGING_DEPOSIT_PERCENT": {
        "group": "Alojamiento", "label": "Anticipo sugerido (%)",
        "description": "Porcentaje de anticipo que se propone al cliente cuando elige pagar una parte en línea.",
        "type": "percent", "default": "20",
    },
    "LODGING_MERCADOPAGO_ENABLED": {
        "group": "Alojamiento", "label": "Habilitar MercadoPago en alojamiento",
        "description": "Activa la opción de pago con MercadoPago cuando la integración esté lista.",
        "type": "bool", "default": "false",
    },
    "AFFILIATION_ANNUAL_FEE": {
        "group": "Afiliación", "label": "Afiliación anual por negocio",
        "description": "Costo anual para mantener el negocio activo. Incluye menú/catálogo digital, fotos, QR, materiales, capacitación, panel de pedidos, reparto, liquidaciones y soporte.",
        "type": "money", "default": "500.0",
    },
    "AFFILIATION_PRICE_1": {
        "group": "Afiliación", "label": "Plan mensual (1 mes)",
        "description": "Precio del plan de 1 mes. Se paga por transferencia y la IA valida el comprobante.",
        "type": "money", "default": "60.0",
    },
    "AFFILIATION_PRICE_3": {
        "group": "Afiliación", "label": "Plan trimestral (3 meses)",
        "description": "Precio del plan de 3 meses.",
        "type": "money", "default": "160.0",
    },
    "AFFILIATION_PRICE_6": {
        "group": "Afiliación", "label": "Plan semestral (6 meses)",
        "description": "Precio del plan de 6 meses.",
        "type": "money", "default": "290.0",
    },
    "DELIVERY_BASE_FEE": {
        "group": "Envíos", "label": "Tarifa base de envío",
        "description": "Costo de envío para distancias dentro del radio incluido.",
        "type": "money", "default": "25.0",
    },
    "MULTI_BUSINESS_ORDERS_ENABLED": {
        "group": "Multinegocio", "label": "Habilitar pedidos multinegocio",
        "description": "Activa pedidos con varios negocios en una sola entrega agrupada.",
        "type": "bool", "default": "false",
    },
    "MULTI_BUSINESS_MAX_BUSINESSES": {
        "group": "Multinegocio", "label": "Máximo de negocios por pedido",
        "description": "Cantidad máxima de negocios distintos permitidos en un pedido multinegocio.",
        "type": "int", "default": "3",
    },
    "MULTI_BUSINESS_EXTRA_FEE": {
        "group": "Multinegocio", "label": "Cargo por negocio adicional",
        "description": "Monto extra de envío por cada negocio adicional visitado (además del envío base).",
        "type": "money", "default": "10.0",
    },
    "DELIVERY_FREE_RADIUS_KM": {
        "group": "Envíos", "label": "Radio incluido (km)",
        "description": "Kilómetros cubiertos por la tarifa base.",
        "type": "float", "default": "6",
    },
    "DELIVERY_EXTRA_FEE_PER_KM": {
        "group": "Envíos", "label": "Costo por km adicional",
        "description": "Cargo extra por cada kilómetro arriba del radio incluido.",
        "type": "money", "default": "5.0",
    },
    "DELIVERY_MAX_KM": {
        "group": "Envíos", "label": "Distancia máxima de entrega (km)",
        "description": "Los pedidos más lejanos se rechazan al momento de pagar. Vacío o 0 desactiva el límite.",
        "type": "float", "default": "12",
    },
    "DELIVERY_WARN_KM": {
        "group": "Envíos", "label": "Aviso por distancia (km)",
        "description": "Si el pedido supera esta distancia se avisa al cliente que podría no tener repartidor.",
        "type": "float", "default": "8",
    },
    "DELIVERY_APPROVAL_KM": {
        "group": "Envíos", "label": "Aprobación del repartidor (km)",
        "description": "Los pedidos que superen esta distancia no se preparan hasta que un repartidor los acepte. Vacío o 0 desactiva la retención.",
        "type": "float", "default": "8",
    },
    "DELIVERY_APPROVAL_TIMEOUT_MIN": {
        "group": "Envíos", "label": "Cancelación automática sin repartidor (min)",
        "description": "Si un pedido retenido no recibe repartidor en este tiempo, se cancela solo y se devuelve el dinero cuando aplica. Vacío o 0 desactiva la cancelación automática.",
        "type": "int", "default": "30",
    },
    "DELIVERY_OPS_V2_ENABLED": {
        "group": "Envíos", "label": "Activar operación sin repartidores",
        "description": "Muestra el aviso de sin repartidores, retiene pedidos y activa alertas y acciones del administrador. Déjalo apagado hasta probar el flujo.",
        "type": "bool", "default": "false",
    },
    "NO_COURIER_WAIT_MIN": {
        "group": "Envíos", "label": "Espera del cliente sin repartidor (min)",
        "description": "Minutos que el cliente puede esperar a que se conecte un repartidor antes de elegir recoger o cancelar.",
        "type": "int", "default": "30",
    },
    "NO_COURIER_DECISION_MIN": {
        "group": "Envíos", "label": "Tiempo para decidir recoger o cancelar (min)",
        "description": "Minutos que tiene el cliente para decidir cuando se agota la espera de repartidor.",
        "type": "int", "default": "15",
    },
    "COURIER_ALERT_MIN": {
        "group": "Envíos", "label": "Aviso al admin por pedido sin repartidor (min)",
        "description": "Minutos que un pedido puede estar listo sin repartidor antes de avisar al administrador.",
        "type": "int", "default": "15",
    },
    "NEAR_CLOSING_MIN": {
        "group": "Envíos", "label": "Aviso de cierre del negocio (min)",
        "description": "Minutos antes del cierre en los que el pedido se manda al negocio para que confirme si aún lo acepta.",
        "type": "int", "default": "30",
    },
    "NEAR_CLOSING_RESPONSE_MIN": {
        "group": "Envíos", "label": "Respuesta del negocio cerca del cierre (min)",
        "description": "Minutos que tiene el negocio para aceptar un pedido cercano al cierre antes de cancelarlo.",
        "type": "int", "default": "10",
    },
    "SCHEDULED_REMINDER_MIN": {
        "group": "Envíos", "label": "Recordatorio de pedido programado (min)",
        "description": "Minutos antes de la hora programada en los que se avisa al negocio para que lo prepare.",
        "type": "int", "default": "60",
    },
    "SCHEDULED_APPROVAL_MIN": {
        "group": "Envíos", "label": "Respuesta a pedido fuera de horario (min)",
        "description": "Minutos que tiene el negocio para aceptar un pedido programado fuera de su horario antes de cancelarlo.",
        "type": "int", "default": "30",
    },
    "SCHEDULED_PREP_WINDOW_MIN": {
        "group": "Envíos", "label": "Ventana de preparación programada (min)",
        "description": "Si el negocio intenta preparar un pedido programado antes de este tiempo, se le advierte sobre productos perecederos.",
        "type": "int", "default": "60",
    },
    "COURIER_SUPPORT_ENABLED": {
        "group": "Envíos", "label": "Permitir apoyo de reparto a negocios",
        "description": "Permite que un negocio con reparto propio solicite un repartidor de TuPedidoJR y pague la tarifa de apoyo.",
        "type": "bool", "default": "false",
    },
    "COURIER_SUPPORT_FEE": {
        "group": "Envíos", "label": "Tarifa de apoyo de reparto",
        "description": "Monto que se descuenta al negocio de su siguiente corte por cada pedido con apoyo de TuPedidoJR.",
        "type": "money", "default": "30.0",
    },
    "COURIER_SUPPORT_ALERT_MIN": {
        "group": "Envíos", "label": "Aviso de apoyo sin repartidor (min)",
        "description": "Minutos sin repartidor para avisar al negocio que su pedido de apoyo sigue esperando.",
        "type": "int", "default": "15",
    },
    "COVERAGE_ENFORCE": {
        "group": "Envíos", "label": "Limitar entregas a Juventino Rosas",
        "description": "Rechaza pedidos a domicilio y envíos de negocio fuera del municipio. Recoger en el negocio no se limita y los mandados tampoco.",
        "type": "bool", "default": "true",
    },
    "COVERAGE_MARGIN_M": {
        "group": "Envíos", "label": "Margen de la frontera municipal (m)",
        "description": "Colchón alrededor del límite del municipio para no cortar domicilios en la orilla. 0 usa el polígono exacto; máximo 5000.",
        "type": "int", "default": "500",
    },
    "SECURITY_ENABLED": {
        "group": "Seguridad", "label": "Activar protección del sitio",
        "description": "Detecta escaneos, inyecciones, scraping y fuerza bruta, y bloquea IPs automáticamente.",
        "type": "bool", "default": "true",
    },
    "SECURITY_AUTO_BLOCK": {
        "group": "Seguridad", "label": "Bloqueo automático de IPs",
        "description": "Bloquea la IP cuando acumula intentos sospechosos. Los bloqueos manuales funcionan aunque esté desactivado.",
        "type": "bool", "default": "true",
    },
    "SECURITY_RATE_LIMIT_PER_MIN": {
        "group": "Seguridad", "label": "Solicitudes por minuto por IP",
        "description": "Máximo de solicitudes en un minuto antes de considerarlo abuso. 0 desactiva el límite.",
        "type": "int", "default": "400",
    },
    "SECURITY_BLOCK_MINUTES": {
        "group": "Seguridad", "label": "Minutos de bloqueo automático",
        "description": "Duración del bloqueo cuando se detecta abuso. Máximo 10080 (7 días).",
        "type": "int", "default": "60",
    },
    "SECURITY_WHITELIST": {
        "group": "Seguridad", "label": "IPs de confianza",
        "description": "IPs o rangos (ej. 187.190.10.5, 10.0.0.0/8) que nunca se bloquean. Sepáralos con coma.",
        "type": "text", "default": "",
    },
    "SECURITY_TRUST_CF": {
        "group": "Seguridad", "label": "Confiar en Cloudflare (CF-Connecting-IP)",
        "description": "Actívalo solo cuando el sitio esté detrás de Cloudflare. Así se usa la IP real del visitante y no la del proxy.",
        "type": "bool", "default": "false",
    },
    "SECURITY_EMAIL_MODE": {
        "group": "Seguridad", "label": "Correos de seguridad",
        "description": "Inmediato: un correo por cada bloqueo. Resumen diario: un solo correo al día. Desactivado: sin correos.",
        "type": "select", "default": "daily",
        "options": [
            {"value": "immediate", "label": "Inmediato (cada bloqueo)"},
            {"value": "daily", "label": "Resumen diario"},
            {"value": "off", "label": "Desactivado"},
        ],
    },
    "SECURITY_ALERT_EMAIL": {
        "group": "Seguridad", "label": "Correo para avisos de seguridad",
        "description": "Destinatario de las alertas. Si lo dejas vacío se usa el correo de contacto.",
        "type": "text", "default": "",
    },
    "MANDADO_ACTIVE": {
        "group": "Mandados", "label": "Permitir mandados",
        "description": "Activa o desactiva el servicio de mandados.",
        "type": "bool", "default": "true",
    },
    "MANDADO_RISK_FIXED_AMOUNT": {
        "group": "Mandados", "label": "Cargo por riesgo (mandado abierto)",
        "description": "Cargo único que paga el cliente en un mandado abierto. Sustituye el porcentaje de riesgo y la comisión de plataforma.",
        "type": "money", "default": "15.0",
    },
    "MANDADO_PREPAY_THRESHOLD": {
        "group": "Mandados", "label": "Prepago obligatorio desde ($)",
        "description": "Los mandados abiertos con este presupuesto o más requieren pago por transferencia antes de publicarse, salvo clientes confiables.",
        "type": "money", "default": "1000.0",
    },
    "MANDADO_TRUSTED_MIN_DAYS": {
        "group": "Mandados", "label": "Antigüedad para cliente confiable (días)",
        "description": "Días mínimos de antigüedad de la cuenta para no pedir prepago.",
        "type": "int", "default": "60",
    },
    "MANDADO_TRUSTED_MIN_COMPLETED": {
        "group": "Mandados", "label": "Pedidos completados para cliente confiable",
        "description": "Pedidos o mandados completados necesarios para no pedir prepago.",
        "type": "int", "default": "5",
    },
    "MANDADO_TRUSTED_MAX_CASH": {
        "group": "Mandados", "label": "Tope de efectivo para cliente confiable ($)",
        "description": "Arriba de este monto se pide prepago aunque el cliente sea confiable. 0 desactiva el tope.",
        "type": "money", "default": "3000.0",
    },
    "MANDADO_PREPAY_ADVANCE_TO_COURIER": {
        "group": "Mandados", "label": "Adelanto al repartidor en prepagos",
        "description": "La plataforma entrega el presupuesto al repartidor antes de comprar. Si se desactiva, el repartidor pone el dinero y se le reembolsa.",
        "type": "bool", "default": "true",
    },
    "SHIPMENT_PLATFORM_FEE": {
        "group": "Motomandados", "label": "Comisión por envío de negocio ($)",
        "description": "Comisión que paga el negocio por cada envío de su cliente. El envío va completo al repartidor.",
        "type": "money", "default": "10.0",
    },
    "SHIPMENT_COD_MAX": {
        "group": "Motomandados", "label": "Tope de cobro contra entrega ($)",
        "description": "Monto máximo que el repartidor puede cobrar en efectivo al entregar un envío de negocio.",
        "type": "money", "default": "1500.0",
    },
    "SHIPMENT_RETURN_PERCENT": {
        "group": "Motomandados", "label": "Cargo por retorno (%)",
        "description": "Porcentaje del envío que se cobra al negocio cuando el cliente no recibe el paquete.",
        "type": "int", "default": "50",
    },
    "RECEIPT_VALIDATION_ENABLED": {
        "group": "Validación de comprobantes", "label": "Analizar comprobantes automáticamente",
        "description": "Analiza tickets y comprobantes de transferencia y calcula un grado de certeza. Con apiCEP, los pedidos por transferencia se marcan pagados si Banxico confirma el pago.",
        "type": "bool", "default": "false",
    },
    "RECEIPT_VALIDATION_PROVIDER": {
        "group": "Validación de comprobantes", "label": "Proveedor de validación",
        "description": "Gemini analiza la imagen y solo sugiere. apiCEP hace OCR y valida contra Banxico; aplica a comprobantes de transferencia.",
        "type": "select", "default": "gemini",
        "options": [
            {"value": "gemini", "label": "Gemini (imagen)"},
            {"value": "apicep", "label": "apiCEP (OCR + Banxico)"},
        ],
    },
    "RECEIPT_GEMINI_FALLBACK_ENABLED": {
        "group": "Validación de comprobantes", "label": "Respaldo con Gemini fuera de horario",
        "description": "Si Banxico está cerrado o no puede validar, analiza el comprobante con Gemini. Solo preaprueba montos bajos y con alta confianza.",
        "type": "bool", "default": "true",
    },
    "RECEIPT_AUTO_APPROVE_MAX_AMOUNT": {
        "group": "Validación de comprobantes", "label": "Límite de autoaprobación fuera de horario",
        "description": "Monto máximo por pedido que se puede preaprobar con Gemini sin admin. Arriba de este monto, el admin debe confirmar.",
        "type": "money", "default": "200.0",
    },
    "RECEIPT_SAME_BANK_MAX_AMOUNT": {
        "group": "Validación de comprobantes", "label": "Límite para transferencias del mismo banco",
        "description": "Monto máximo para preaprobar una transferencia del mismo banco. No tiene CEP de Banxico, así que el riesgo es mayor.",
        "type": "money", "default": "200.0",
    },
    "RECEIPT_GEMINI_MIN_CONFIDENCE": {
        "group": "Validación de comprobantes", "label": "Confianza mínima de Gemini",
        "description": "Porcentaje mínimo para preaprobar un pago fuera de horario.",
        "type": "int", "default": "95",
    },
    "RECEIPT_CEP_RETRY_INTERVAL_MIN": {
        "group": "Validación de comprobantes", "label": "Reintento CEP (minutos)",
        "description": "Cada cuántos minutos se reintenta validar con Banxico un pago pendiente.",
        "type": "int", "default": "15",
    },
    "RECEIPT_CEP_RETRY_MAX_ATTEMPTS": {
        "group": "Validación de comprobantes", "label": "Máximo de reintentos CEP",
        "description": "Intentos antes de mandar el comprobante a revisión manual.",
        "type": "int", "default": "6",
    },
    "RECEIPT_REVIEW_TIMEOUT_MIN": {
        "group": "Validación de comprobantes", "label": "Tiempo de revisión de pago (minutos)",
        "description": "Si un pago por transferencia no se confirma en este tiempo, el pedido se cancela. Aplica a pedidos retenidos por monto o revisión.",
        "type": "int", "default": "30",
    },
    "APICEP_API_KEY": {
        "group": "Validación de comprobantes", "label": "apiCEP API key",
        "description": "Clave secreta de apiCEP. Se usa solo en el servidor.",
        "type": "password", "default": "",
    },
    "APICEP_BENEFICIARY_BANK": {
        "group": "Validación de comprobantes", "label": "Banco beneficiario apiCEP",
        "description": "Opcional: se deduce de la CLABE de la plataforma. Si la CLABE no se reconoce, escribe el nombre exacto: BANAMEX, AZTECA, BBVA MEXICO, SANTANDER, BANORTE, HSBC.",
        "type": "text", "default": "",
    },
    "GEMINI_API_KEY": {
        "group": "Validación de comprobantes", "label": "Gemini API key",
        "description": "Clave gratuita de Google AI Studio: https://aistudio.google.com/apikey",
        "type": "text", "default": "",
    },
    "GEMINI_MODEL": {
        "group": "Validación de comprobantes", "label": "Modelo de Gemini",
        "description": "Modelo usado para leer imágenes y PDF. Ejemplo: gemini-3.5-flash-lite.",
        "type": "text", "default": "gemini-3.5-flash-lite",
    },
    "WHATSAPP_VERIFICATION_MODE": {
        "group": "WhatsApp", "label": "Modo de verificación",
        "description": "Manual: un administrador envía el código desde la app. Meta: el sistema lo envía por la API oficial.",
        "type": "select", "default": "manual",
        "options": [
            {"value": "manual", "label": "Manual (WhatsApp Business app)"},
            {"value": "meta", "label": "Automático (Meta Cloud API)"},
        ],
    },
    "WHATSAPP_API_TOKEN": {
        "group": "WhatsApp", "label": "Token de Meta",
        "description": "Token de acceso de la app de Meta con permiso para enviar mensajes.",
        "type": "password", "default": "",
    },
    "WHATSAPP_PHONE_NUMBER_ID": {
        "group": "WhatsApp", "label": "Phone Number ID",
        "description": "Identificador del número de WhatsApp en Meta.",
        "type": "text", "default": "",
    },
    "WHATSAPP_TEMPLATE_NAME": {
        "group": "WhatsApp", "label": "Plantilla de código",
        "description": "Nombre de la plantilla de autenticación aprobada en Meta.",
        "type": "text", "default": "codigo_confirmacion",
    },
    "WHATSAPP_TEMPLATE_LANG": {
        "group": "WhatsApp", "label": "Idioma de la plantilla",
        "description": "Código de idioma de la plantilla. Ejemplo: es_MX.",
        "type": "text", "default": "es_MX",
    },
    "WHATSAPP_API_VERSION": {
        "group": "WhatsApp", "label": "Versión de Graph API",
        "description": "Versión de la API de Meta. Ejemplo: v23.0.",
        "type": "text", "default": "v23.0",
    },
    "WHATSAPP_CODE_TTL_MIN": {
        "group": "WhatsApp", "label": "Vigencia del código (minutos)",
        "description": "Tiempo que el cliente tiene para escribir el código.",
        "type": "int", "default": "10",
    },
    "CART_REMINDERS_ENABLED": {
        "group": "Carrito abandonado", "label": "Activar recordatorios de carrito",
        "description": "Envía un solo recordatorio por carrito abandonado usando el canal disponible (push, correo o WhatsApp).",
        "type": "bool", "default": "true",
    },
    "CART_REMINDER_IDLE_MIN": {
        "group": "Carrito abandonado", "label": "Minutos de inactividad para recordar",
        "description": "Tiempo que debe pasar desde la última actividad del carrito antes de enviar el recordatorio.",
        "type": "int", "default": "45",
    },
    "CART_REMINDER_MAX_HOURS": {
        "group": "Carrito abandonado", "label": "Vigencia máxima del carrito para recordar (horas)",
        "description": "Carritos con más tiempo sin actividad ya no reciben recordatorio.",
        "type": "int", "default": "24",
    },
    "CART_REMINDER_CLEANUP_DAYS": {
        "group": "Carrito abandonado", "label": "Días para borrar carritos viejos",
        "description": "Carritos sin actividad por más de estos días se eliminan automáticamente. 0 desactiva la limpieza.",
        "type": "int", "default": "30",
    },
    "WHATSAPP_CART_REMINDER_ENABLED": {
        "group": "Carrito abandonado", "label": "Enviar recordatorios de carrito por WhatsApp",
        "description": "Requiere API oficial de Meta configurada, plantilla aprobada y consentimiento del invitado. Si falla o no está listo, se omite.",
        "type": "bool", "default": "false",
    },
    "WHATSAPP_CART_REMINDER_TEMPLATE": {
        "group": "Carrito abandonado", "label": "Plantilla de WhatsApp para carrito",
        "description": "Nombre de la plantilla aprobada de Meta. Debe tener 3 variables: {{1}} nombre, {{2}} negocio y {{3}} enlace de recuperación.",
        "type": "text", "default": "recordatorio_carrito",
    },
    "GEMINI_ESCALATION_ENABLED": {
        "group": "Validación de comprobantes", "label": "Reintentar con modelo superior",
        "description": "Si el modelo principal lee el comprobante con poca confianza o le faltan datos, reintenta con un modelo más potente.",
        "type": "bool", "default": "true",
    },
    "GEMINI_ESCALATION_MODEL": {
        "group": "Validación de comprobantes", "label": "Modelo de respaldo",
        "description": "Modelo que se usa solo cuando el principal no lee bien el comprobante. Ejemplo: gemini-3.8-flash.",
        "type": "text", "default": "gemini-3.8-flash",
    },
    "GEMINI_ESCALATION_MIN_CONFIDENCE": {
        "group": "Validación de comprobantes", "label": "Confianza mínima para reintentar",
        "description": "Si el modelo principal devuelve menos de este porcentaje, se reintenta con el modelo de respaldo.",
        "type": "int", "default": "85",
    },
    "RECEIPT_AMOUNT_TOLERANCE": {
        "group": "Validación de comprobantes", "label": "Tolerancia de monto ($)",
        "description": "Diferencia permitida entre el monto del comprobante y el monto esperado.",
        "type": "money", "default": "10.0",
    },
    "RECEIPT_DATE_WINDOW_HOURS": {
        "group": "Validación de comprobantes", "label": "Ventana de fecha (horas)",
        "description": "Margen permitido entre la fecha del comprobante y la fecha del pedido.",
        "type": "int", "default": "48",
    },
    "CANCELLATION_WINDOW_MIN": {
        "group": "Cancelaciones", "label": "Minutos de gracia",
        "description": "Tiempo que tiene el cliente para cancelar después de que el negocio confirma.",
        "type": "int", "default": "5",
    },
    "CANCELLATION_REFUND_ENABLED": {
        "group": "Cancelaciones", "label": "Generar reembolsos",
        "description": "Marca como reembolso pendiente los pedidos pagados que se cancelan.",
        "type": "bool", "default": "true",
    },
    "RESTAURANT_TIMEZONE": {
        "group": "Horarios", "label": "Zona horaria",
        "description": "Zona horaria usada para los horarios de los negocios.",
        "type": "text", "default": "America/Mexico_City",
    },
    "OSRM_URL": {
        "group": "Rutas", "label": "Servidor OSRM",
        "description": "URL de OSRM, por ejemplo http://osrm:5000. Vacío usa distancia lineal.",
        "type": "text", "default": "",
    },
    "MP_ENABLED": {
        "group": "Pagos", "label": "Mercado Pago",
        "description": "Habilitar pagos en línea con Mercado Pago.",
        "type": "bool", "default": "false",
    },
    "TRANSFER_ENABLED": {
        "group": "Pagos", "label": "Transferencia bancaria",
        "description": "Habilitar pagos por transferencia.",
        "type": "bool", "default": "true",
    },
    "CEP_ENABLED": {
        "group": "Pagos", "label": "Validar transferencias con Banxico (CEP)",
        "description": "El cliente valida su transferencia con la clave de rastreo o subiendo su comprobante. Requiere la CLABE de la plataforma configurada abajo.",
        "type": "bool", "default": "false",
    },
    "BANK_NAME": {
        "group": "Pagos", "label": "Banco de la plataforma",
        "description": "El cliente transfiere a TuPedidoJR, no al negocio.",
        "type": "text", "default": "",
    },
    "BANK_ACCOUNT_HOLDER": {
        "group": "Pagos", "label": "Titular de la cuenta de la plataforma",
        "description": "Nombre que verá el cliente al transferir.",
        "type": "text", "default": "",
    },
    "BANK_CLABE": {
        "group": "Pagos", "label": "CLABE de la plataforma",
        "description": "CLABE de 18 dígitos donde TuPedidoJR recibe las transferencias.",
        "type": "text", "default": "",
    },
    "BANK_CARD": {
        "group": "Pagos", "label": "Tarjeta de la plataforma (opcional)",
        "description": "Dato adicional para transferencias o depósitos.",
        "type": "text", "default": "",
    },
    "BANK_NAME_2": {
        "group": "Pagos", "label": "Banco de la segunda cuenta",
        "description": "Segundo banco para recibir transferencias. Ejemplo: Banco Azteca.",
        "type": "text", "default": "",
    },
    "BANK_ACCOUNT_HOLDER_2": {
        "group": "Pagos", "label": "Titular de la segunda cuenta",
        "description": "Nombre que verá el cliente al transferir a la segunda cuenta.",
        "type": "text", "default": "",
    },
    "BANK_CLABE_2": {
        "group": "Pagos", "label": "CLABE de la segunda cuenta",
        "description": "CLABE de 18 dígitos del segundo banco. Se usa para clientes del banco principal.",
        "type": "text", "default": "",
    },
    "BANK_CARD_2": {
        "group": "Pagos", "label": "Tarjeta de la segunda cuenta (opcional)",
        "description": "Dato adicional para transferencias o depósitos.",
        "type": "text", "default": "",
    },
    "WHATSAPP_SUPPORT": {
        "group": "Soporte", "label": "WhatsApp de soporte",
        "description": "Número con lada país, sin espacios. Ej. 524121234567.",
        "type": "text", "default": "",
    },
    "CONTACT_EMAIL": {
        "group": "Soporte", "label": "Correo de contacto",
        "description": "Correo público de la plataforma para soporte, dudas y avisos.",
        "type": "text", "default": "tupedidojr@gmail.com",
    },
    "PEAK_BONUS_ENABLED": {
        "group": "Repartidores", "label": "Bono por hora pico",
        "description": "Activa un pago extra por entrega durante una franja horaria.",
        "type": "bool", "default": "false",
    },
    "PEAK_BONUS_START": {
        "group": "Repartidores", "label": "Inicio de hora pico",
        "description": "Formato HH:MM. Ej. 13:00.",
        "type": "text", "default": "13:00",
    },
    "PEAK_BONUS_END": {
        "group": "Repartidores", "label": "Fin de hora pico",
        "description": "Formato HH:MM. Ej. 15:00.",
        "type": "text", "default": "15:00",
    },
    "PEAK_BONUS_AMOUNT": {
        "group": "Repartidores", "label": "Monto del bono",
        "description": "Se suma a la ganancia del repartidor por cada entrega en esa franja.",
        "type": "money", "default": "5.0",
    },
    "MAX_ACTIVE_SERVICES": {
        "group": "Repartidores", "label": "Servicios activos por repartidor",
        "description": "Cuántos pedidos, mandados y envíos puede traer al mismo tiempo. Mínimo 1.",
        "type": "int", "default": "5",
    },
    "WARN_ACTIVE_SERVICES": {
        "group": "Repartidores", "label": "Aviso de servicios activos",
        "description": "Al llegar a esta cantidad se le advierte al repartidor antes de aceptar otro servicio.",
        "type": "int", "default": "4",
    },
    "DELIVERY_BATCH_RADIUS_KM": {
        "group": "Repartidores", "label": "Radio para agrupar pedidos (km)",
        "description": "Distancia máxima entre entregas para sugerir un grupo. Si la ciudad es pequeña, 1.5 km funciona bien.",
        "type": "float", "default": "1.5",
    },
    "DELIVERY_BATCH_MAX_ORDERS": {
        "group": "Repartidores", "label": "Máximo de pedidos por grupo",
        "description": "Cuántos pedidos puede sugerir juntos el monitor. Nunca supera el límite de servicios activos.",
        "type": "int", "default": "3",
    },
    "DELIVERY_AUTO_GROUP_ENABLED": {
        "group": "Repartidores", "label": "Asignación automática de grupos",
        "description": "Si está activo, el sistema asigna solo los grupos de pedidos cercanos al repartidor disponible con cupo y más cercano al primer negocio.",
        "type": "bool", "default": "true",
    },
    "DELIVERY_LATE_MINUTES": {
        "group": "Repartidores", "label": "Minutos para entrega tardía",
        "description": "Si un pedido tarda más que estos minutos desde que se colocó hasta que se entregó, se marca como tardío en las métricas de reparto.",
        "type": "int", "default": "60",
    },
    "DELAY_ALERT_ENABLED": {
        "group": "Repartidores", "label": "Alertas de demora",
        "description": "Si está activo, avisa al cliente, al negocio y al repartidor cuando un pedido tarda más de lo prometido.",
        "type": "bool", "default": "true",
    },
    "DELAY_ALERT_GRACE_MIN": {
        "group": "Repartidores", "label": "Margen antes de avisar demora",
        "description": "Minutos extra después de la hora prometida antes de enviar la alerta de demora.",
        "type": "int", "default": "10",
    },
    "DELIVERY_GEOFENCE_ENABLED": {
        "group": "Repartidores", "label": "Validar ubicación al entregar",
        "description": "Si está activo, el repartidor debe estar cerca de la dirección registrada para confirmar una entrega.",
        "type": "bool", "default": "true",
    },
    "DELIVERY_GEOFENCE_RADIUS_KM": {
        "group": "Repartidores", "label": "Radio de validación de entrega (km)",
        "description": "Distancia máxima permitida entre el repartidor y la dirección de entrega. 0.25 km equivale a 250 metros.",
        "type": "float", "default": "0.25",
    },
    "BUSINESS_SUMMARY_PUSH_ENABLED": {
        "group": "Correos", "label": "Resumen semanal también por push",
        "description": "Además del correo electrónico, envía una notificación push con el resumen semanal a dueños y encargados.",
        "type": "bool", "default": "true",
    },
    "FAILED_FOOD_RETRY_MIN": {
        "group": "Incidencias", "label": "Minutos de reentrega (comida)",
        "description": "Tiempo máximo para reintentar entregar comida antes de desecharla.",
        "type": "int", "default": "60",
    },
    "CUSTODY_HOURS": {
        "group": "Incidencias", "label": "Horas de resguardo (no perecederos)",
        "description": "Tiempo que un producto no perecedero puede estar en la oficina antes de devolverse.",
        "type": "int", "default": "48",
    },
    "REDELIVERY_FEE": {
        "group": "Incidencias", "label": "Costo de reentrega",
        "description": "Monto que paga el cliente por una segunda entrega.",
        "type": "money", "default": "15.0",
    },
    "INCIDENT_AUTHORIZATION_LIMIT": {
        "group": "Incidencias", "label": "Tope de autorización por culpa del repartidor",
        "description": "Arriba de este monto, el admin decide si la empresa absorbe el producto.",
        "type": "money", "default": "500.0",
    },
    "OFFICE_ADDRESS": {
        "group": "Incidencias", "label": "Dirección de la oficina",
        "description": "Lugar donde se resguardan los productos no perecederos.",
        "type": "text", "default": "",
    },
    "OFFICE_LAT": {
        "group": "Incidencias", "label": "Latitud de la oficina",
        "description": "Coordenada para el mapa de resguardo.",
        "type": "text", "default": "",
    },
    "OFFICE_LNG": {
        "group": "Incidencias", "label": "Longitud de la oficina",
        "description": "Coordenada para el mapa de resguardo.",
        "type": "text", "default": "",
    },
    "INSTALLMENT_MAX_COUNT": {
        "group": "Clientes", "label": "Abonos máximos",
        "description": "En cuántos pedidos se puede dividir una deuda pendiente.",
        "type": "int", "default": "5",
    },
    "INSTALLMENT_MIN_AMOUNT": {
        "group": "Clientes", "label": "Abono mínimo",
        "description": "Monto mínimo por abono al dividir una deuda.",
        "type": "money", "default": "50.0",
    },
    "REQUIRE_EMAIL_VERIFICATION": {
        "group": "Clientes", "label": "Exigir correo confirmado para pedir",
        "description": "Si se activa, el cliente debe confirmar su correo desde el primer pedido. Si se desactiva, se aplica el margen de pedidos de cortesía.",
        "type": "bool", "default": "false",
    },
    "RECHARGES_ENABLED": {
        "group": "Recargas", "label": "Mostrar recargas de tiempo aire",
        "description": "Actívalo solo cuando el proveedor automático esté conectado. Si está apagado, no se ofrece la recarga en el carrito ni al repartidor.",
        "type": "bool", "default": "false",
    },
    "SIVETEL_ENABLED": {
        "group": "Recargas", "label": "Procesar recargas con Sivetel",
        "description": "Activa el envío automático de recargas a Sivetel. Requiere cuenta, usuario y contraseña de la API.",
        "type": "bool", "default": "false",
    },
    "SIVETEL_BASE_URL": {
        "group": "Recargas", "label": "Sivetel URL de la API",
        "description": "URL base del Web Service. En producción: https://app.sivetel.com/ApiWS",
        "type": "text", "default": "https://app.sivetel.com/ApiWS",
    },
    "SIVETEL_ACCOUNT": {
        "group": "Recargas", "label": "Sivetel cuenta",
        "description": "Número de cuenta con el que te registraste en Sivetel.",
        "type": "text", "default": "",
    },
    "SIVETEL_USER": {
        "group": "Recargas", "label": "Sivetel usuario",
        "description": "Usuario de la API generado por Sivetel.",
        "type": "text", "default": "",
    },
    "SIVETEL_PASSWORD": {
        "group": "Recargas", "label": "Sivetel contraseña",
        "description": "Contraseña de la API. Se usa solo en el servidor.",
        "type": "password", "default": "",
    },
    "SIVETEL_TIMEOUT_SECONDS": {
        "group": "Recargas", "label": "Sivetel tiempo máximo",
        "description": "Segundos de espera por respuesta de Sivetel. Su documentación maneja hasta 90 segundos.",
        "type": "int", "default": "90",
    },
    "EMAIL_VERIFICATION_GRACE_ORDERS": {
        "group": "Clientes", "label": "Pedidos de cortesía sin correo",
        "description": "Cuántos pedidos puede hacer un cliente nuevo sin confirmar su correo. Al llegar al límite, se le pide confirmarlo para seguir pidiendo.",
        "type": "int", "default": "3",
    },
    "LOYALTY_ENABLED": {
        "group": "Lealtad", "label": "Programa de puntos",
        "description": "Activa los puntos por compra y los referidos.",
        "type": "bool", "default": "true",
    },
    "LOYALTY_VISIBLE": {
        "group": "Lealtad", "label": "Mostrar puntos a los clientes",
        "description": "Si lo desactivas, se ocultan los puntos y referidos en la web y la app.",
        "type": "bool", "default": "true",
    },
    "LOYALTY_POINTS_PER_100": {
        "group": "Lealtad", "label": "Puntos por cada $100",
        "description": "Puntos que gana el cliente por cada $100 de compra.",
        "type": "float", "default": "5",
    },
    "LOYALTY_VALUE_PER_POINT": {
        "group": "Lealtad", "label": "Valor de cada punto",
        "description": "Pesos que descuenta cada punto al canjearlo.",
        "type": "money", "default": "0.1",
    },
    "LOYALTY_REVIEW_POINTS": {
        "group": "Lealtad", "label": "Puntos por reseñar un pedido",
        "description": "Puntos que recibe el cliente al enviar la primera reseña de un pedido entregado. 0 desactiva el bono.",
        "type": "int", "default": "10",
    },
    "REVIEW_REMINDER_ENABLED": {
        "group": "Reseñas", "label": "Activar recordatorios de reseña",
        "description": "Envía un aviso al cliente cuando un pedido entregado cumple el tiempo configurado sin reseña.",
        "type": "bool", "default": "true",
    },
    "REVIEW_REMINDER_DELAY_MIN": {
        "group": "Reseñas", "label": "Minutos después de entregar para recordar",
        "description": "Tiempo de espera después de la entrega antes de pedir la calificación.",
        "type": "int", "default": "120",
    },
    "MEMBERSHIP_RENEWAL_WINDOW_DAYS": {
        "group": "Membresías", "label": "Días antes de vencer para renovar",
        "description": "Días previos al vencimiento en que se permite comprar la renovación anticipada y se envía el aviso.",
        "type": "int", "default": "3",
    },
    "MEMBERSHIP_RENEWAL_REMINDER_ENABLED": {
        "group": "Membresías", "label": "Activar aviso de renovación",
        "description": "Envía push y correo cuando una membresía activa está por vencer.",
        "type": "bool", "default": "true",
    },
    "REFERRAL_BONUS_POINTS": {
        "group": "Lealtad", "label": "Bono por referido",
        "description": "Puntos para el cliente y para quien lo invitó.",
        "type": "int", "default": "50",
    },
    "REFERRAL_REWARD_MODE": {
        "group": "Lealtad", "label": "Recompensa por referido",
        "description": "Crédito en pesos o puntos de lealtad. El crédito se aplica automáticamente, máximo uno por pedido.",
        "type": "select", "default": "credit",
        "options": [
            {"value": "credit", "label": "Crédito en pesos"},
            {"value": "points", "label": "Puntos de lealtad"},
        ],
    },
    "REFERRAL_CREDIT_AMOUNT": {
        "group": "Lealtad", "label": "Crédito por referido ($)",
        "description": "Monto que recibe el nuevo usuario y quien lo invitó.",
        "type": "money", "default": "10.0",
    },
    "REFERRAL_CREDIT_MAX_PER_ORDER": {
        "group": "Lealtad", "label": "Crédito máximo por pedido ($)",
        "description": "Tope de crédito que se aplica en un solo pedido.",
        "type": "money", "default": "10.0",
    },
    "REFERRAL_CREDIT_EXPIRES_DAYS": {
        "group": "Lealtad", "label": "Vigencia del crédito (días)",
        "description": "Días que dura el crédito de referidos antes de vencer.",
        "type": "int", "default": "90",
    },
    "EMAIL_ENABLED": {
        "group": "Correos", "label": "Activar correos del sistema",
        "description": "Envía bienvenidas, manuales y recuperación de contraseña.",
        "type": "bool", "default": "false",
    },
    "SMTP_HOST": {
        "group": "Correos", "label": "Servidor SMTP",
        "description": "Ej. smtp.gmail.com, smtp.resend.com o smtp.sendgrid.net.",
        "type": "text", "default": "",
    },
    "SMTP_PORT": {
        "group": "Correos", "label": "Puerto SMTP",
        "description": "Normalmente 587 con STARTTLS o 465 con SSL.",
        "type": "int", "default": "587",
    },
    "SMTP_USERNAME": {
        "group": "Correos", "label": "Usuario SMTP",
        "description": "Usuario o API key del proveedor de correo.",
        "type": "text", "default": "",
    },
    "SMTP_PASSWORD": {
        "group": "Correos", "label": "Contraseña o API key SMTP",
        "description": "Se guarda en la configuración del sistema.",
        "type": "password", "default": "",
    },
    "SMTP_USE_TLS": {
        "group": "Correos", "label": "Usar STARTTLS",
        "description": "Actívalo normalmente con el puerto 587.",
        "type": "bool", "default": "true",
    },
    "SMTP_USE_SSL": {
        "group": "Correos", "label": "Usar SSL directo",
        "description": "Actívalo con el puerto 465; desactiva STARTTLS.",
        "type": "bool", "default": "false",
    },
    "SMTP_FROM_NAME": {
        "group": "Correos", "label": "Nombre del remitente",
        "description": "Nombre que verá el destinatario.",
        "type": "text", "default": "TuPedidoJR",
    },
    "SMTP_FROM_EMAIL": {
        "group": "Correos", "label": "Correo remitente",
        "description": "Debe estar autorizado por el proveedor SMTP.",
        "type": "text", "default": "",
    },
    "APP_PUBLIC_URL": {
        "group": "Correos", "label": "URL pública de la plataforma",
        "description": "Se usa en enlaces de correos y manuales.",
        "type": "text", "default": "http://localhost:8080",
    },
    "R2_ACCOUNT_ID": {
        "group": "Imágenes (R2)", "label": "Cloudflare Account ID",
        "description": "Identificador de la cuenta de Cloudflare. Un bucket por proyecto.",
        "type": "text", "default": "",
    },
    "R2_ACCESS_KEY_ID": {
        "group": "Imágenes (R2)", "label": "Access Key ID de R2",
        "description": "Se genera en R2 → Manage R2 API Tokens. Se guarda oculta.",
        "type": "password", "default": "",
    },
    "R2_SECRET_ACCESS_KEY": {
        "group": "Imágenes (R2)", "label": "Secret Access Key de R2",
        "description": "Se genera una sola vez al crear el token. Se guarda oculta.",
        "type": "password", "default": "",
    },
    "R2_PUBLIC_BUCKET": {
        "group": "Imágenes (R2)", "label": "Bucket público",
        "description": "Ej. tupedidojr-media. Usa un bucket distinto para cada proyecto.",
        "type": "text", "default": "",
    },
    "R2_PUBLIC_URL": {
        "group": "Imágenes (R2)", "label": "URL pública del bucket",
        "description": "URL r2.dev o dominio propio, sin barra final. Ej. https://media.tupedidojr.com",
        "type": "text", "default": "",
    },
    "R2_PRIVATE_BUCKET": {
        "group": "Imágenes (R2)", "label": "Bucket privado (opcional)",
        "description": "Para comprobantes y documentos privados. Se usará en una siguiente fase.",
        "type": "text", "default": "",
    },
}


class SettingValue(BaseModel):
    key: str
    value: str | None


class SettingsUpdate(BaseModel):
    values: dict[str, str | bool | int | float]


def _normalize_value(key: str, raw) -> str:
    meta = KNOWN_SETTINGS[key]
    kind = meta["type"]

    if kind == "bool":
        if isinstance(raw, bool):
            return "true" if raw else "false"
        text = str(raw).strip().lower()
        if text in ("1", "true", "si", "sí", "yes", "on"):
            return "true"
        if text in ("0", "false", "no", "off"):
            return "false"
        raise HTTPException(status_code=400, detail=f"{meta['label']}: valor booleano inválido")

    if kind in ("percent", "money", "float"):
        try:
            number = Decimal(str(raw).strip())
        except (InvalidOperation, AttributeError):
            raise HTTPException(status_code=400, detail=f"{meta['label']}: número inválido")
        if number < 0:
            raise HTTPException(status_code=400, detail=f"{meta['label']}: no puede ser negativo")
        if kind == "percent" and number > 100:
            raise HTTPException(status_code=400, detail=f"{meta['label']}: máximo 100")
        return f"{number}"

    if kind == "int":
        try:
            number = int(str(raw).strip())
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{meta['label']}: entero inválido")
        if number < 0:
            raise HTTPException(status_code=400, detail=f"{meta['label']}: no puede ser negativo")
        return str(number)

    if kind == "select":
        value = str(raw).strip()
        allowed = {option["value"] for option in meta.get("options", [])}
        if value not in allowed:
            raise HTTPException(status_code=400, detail=f"{meta['label']}: opción inválida")
        return value

    value = str(raw).strip()
    if key in ("BANK_CLABE", "BANK_CLABE_2") and value:
        digits = "".join(ch for ch in value if ch.isdigit())
        if not _clabe_checksum_ok(digits):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{meta['label']}: CLABE inválida. Deben ser 18 dígitos "
                    "con dígito verificador correcto."
                ),
            )
        if not clabe.BANKS.get(digits[:3]):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{meta['label']}: el banco de la CLABE no está reconocido "
                    "para validar transferencias."
                ),
            )
        value = digits
    return value


@router.get("/public")
async def public_settings(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Setting).where(Setting.key == "WHATSAPP_SUPPORT"))
    row = result.scalar_one_or_none()
    return {"whatsapp_support": (row.value if row else "") or ""}


@router.get("")
async def list_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    result = await db.execute(select(Setting))
    stored = {row.key: row.value for row in result.scalars().all()}

    groups: dict[str, list[dict]] = {}
    for key, meta in KNOWN_SETTINGS.items():
        is_secret = meta["type"] == "password"
        stored_value = stored.get(key, meta["default"])
        item = {
            "key": key,
            "label": meta["label"],
            "description": meta["description"],
            "type": meta["type"],
            "value": "" if is_secret else stored_value,
            "default": meta["default"],
        }
        if is_secret:
            item["has_value"] = bool(stored_value)
        if meta.get("options"):
            item["options"] = meta["options"]
        groups.setdefault(meta["group"], []).append(item)

    return {
        "groups": [
            {"name": name, "settings": items}
            for name, items in groups.items()
        ]
    }


@router.patch("")
async def update_settings(
    body: SettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_superuser),
):
    unknown = [key for key in body.values if key not in KNOWN_SETTINGS]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Configuración desconocida: {', '.join(unknown)}",
        )

    result = await db.execute(select(Setting))
    existing = {row.key: row for row in result.scalars().all()}

    updated: dict[str, str] = {}
    audit_values: dict[str, str] = {}
    for key, raw in body.values.items():
        meta = KNOWN_SETTINGS[key]
        is_secret = meta["type"] == "password"
        if is_secret and not str(raw or "").strip():
            # El panel envía vacío para no cambiar la contraseña guardada.
            continue
        value = _normalize_value(key, raw)
        setting = existing.get(key)
        if setting:
            setting.value = value
        else:
            db.add(Setting(
                key=key,
                value=value,
                description=meta["description"],
            ))
        updated[key] = value
        audit_values[key] = "***" if is_secret else value

    await log_action(
        db, current_user.id, "settings.update", "settings", None,
        {"values": audit_values},
    )
    await db.commit()
    settings_cache.clear()
    if any(key.startswith("R2_") for key in body.values):
        storage_service.reset_cache()
    return {"updated": audit_values}
