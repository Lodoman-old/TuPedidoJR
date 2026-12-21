from fastapi import APIRouter

from app.api.v1.auth import router as auth_router
from app.api.v1.restaurants import router as restaurants_router
from app.api.v1.reservations import router as reservations_router, restaurant_router as restaurant_reservations_router
from app.api.v1.store_requests import router as store_requests_router, store_router as store_requests_store_router
from app.api.v1.orders import router as orders_router
from app.api.v1.delivery import router as delivery_router
from app.api.v1.reviews import router as reviews_router
from app.api.v1.chat import router as chat_router
from app.api.v1.booking_chat import router as booking_chat_router
from app.api.v1.service_chat import router as service_chat_router
from app.api.v1.chat_ops import router as chat_ops_router
from app.api.v1.chat_ws import router as chat_ws_router
from app.api.v1.payments import router as payments_router
from app.api.v1.profile import router as profile_router
from app.api.v1.multi_orders import router as multi_orders_router
from app.api.v1.coupons import router as coupons_router
from app.api.v1.geocode import router as geocode_router
from app.api.v1.mandados import router as mandados_router
from app.api.v1.shipments import (
    courier_router as courier_shipments_router,
    public_router as public_shipments_router,
    store_router as store_shipments_router,
)
from app.api.v1.upload import router as upload_router
from app.api.v1.map import router as map_router
from app.api.v1.push import router as push_router
from app.api.v1.settings import router as settings_router
from app.api.v1.reports import router as reports_router
from app.api.v1.admin_payouts import router as admin_payouts_router
from app.api.v1.admin_mandados import router as admin_mandados_router
from app.api.v1.admin_dashboard import router as admin_dashboard_router
from app.api.v1.admin_delivery import router as admin_delivery_router
from app.api.v1.admin_surcharges import router as admin_surcharges_router
from app.api.v1.admin_chat import router as admin_chat_router
from app.api.v1.admin_orders import router as admin_orders_router
from app.api.v1.admin_audit import router as admin_audit_router
from app.api.v1.admin_receipts import router as admin_receipts_router
from app.api.v1.admin_transfers import router as admin_transfers_router
from app.api.v1.admin_incidents import router as admin_incidents_router
from app.api.v1.admin_restaurants import router as admin_restaurants_router
from app.api.v1.admin_security import router as admin_security_router
from app.api.v1.admin_users import router as admin_users_router
from app.api.v1.admin_online import router as admin_online_router
from app.api.v1.admin_agenda import router as admin_agenda_router
from app.api.v1.admin_lodging import router as admin_lodging_router
from app.api.v1.admin_coupons import router as admin_coupons_router
from app.api.v1.admin_memberships import router as admin_memberships_router
from app.api.v1.memberships import router as memberships_router
from app.api.v1.agenda import router as agenda_router
from app.api.v1.rentals import router as rentals_router
from app.api.v1.lodging import router as lodging_router
from app.api.v1.recargas import router as recargas_router, admin_router as admin_recargas_router
from app.api.v1.restaurant_registration import router as restaurant_registration_router
from app.api.v1.team import router as team_router
from app.api.v1.analytics import router as analytics_router
from app.api.v1.verification import router as verification_router
from app.api.v1.admin_verifications import router as admin_verifications_router
from app.api.v1.business_coupons import router as business_coupons_router
from app.api.v1.balance import router as balance_router
from app.api.v1.cart import router as cart_router
from app.api.v1.debug import router as debug_router

router = APIRouter(prefix="/api/v1")

router.include_router(auth_router, prefix="/auth", tags=["Autenticación"])
router.include_router(restaurants_router, prefix="/restaurants", tags=["Restaurantes"])
router.include_router(reservations_router, prefix="/reservations", tags=["Reservaciones"])
router.include_router(restaurant_reservations_router, prefix="/restaurants", tags=["Reservaciones"])
router.include_router(store_requests_router, prefix="/store-requests", tags=["Solicitudes de tienda"])
router.include_router(store_requests_store_router, prefix="/restaurants", tags=["Solicitudes de tienda"])
router.include_router(orders_router, prefix="/orders", tags=["Pedidos"])
router.include_router(multi_orders_router, prefix="/multi-orders", tags=["Pedidos multinegocio"])
router.include_router(delivery_router, prefix="/delivery", tags=["Repartidores"])
router.include_router(reviews_router, prefix="/reviews", tags=["Reseñas"])
router.include_router(chat_router, prefix="/chat", tags=["Chat"])
router.include_router(booking_chat_router, prefix="/booking-chat", tags=["Chat"])
router.include_router(service_chat_router, prefix="/service-chat", tags=["Chat"])
router.include_router(chat_ops_router, prefix="/chat-ops", tags=["Chat"])
router.include_router(chat_ws_router, tags=["Chat"])
router.include_router(payments_router, prefix="/payments", tags=["Pagos"])
router.include_router(balance_router, prefix="/balance", tags=["Saldo pendiente"])
router.include_router(profile_router, prefix="/profile", tags=["Perfil"])
router.include_router(cart_router, prefix="/cart", tags=["Carrito"])
router.include_router(coupons_router, prefix="/coupons", tags=["Cupones"])
router.include_router(memberships_router, prefix="/memberships", tags=["Membresías"])
router.include_router(geocode_router, prefix="/geocode", tags=["Geocodificación"])
router.include_router(mandados_router, prefix="/mandados", tags=["Mandados"])
router.include_router(store_shipments_router, prefix="/restaurants", tags=["Envíos"])
router.include_router(courier_shipments_router, prefix="/delivery", tags=["Envíos"])
router.include_router(public_shipments_router, prefix="/shipments", tags=["Envíos"])
router.include_router(upload_router, prefix="/upload", tags=["Cargas"])
router.include_router(map_router, prefix="/map", tags=["Mapa"])
router.include_router(push_router, prefix="/push", tags=["Notificaciones"])
router.include_router(settings_router, prefix="/settings", tags=["Configuración"])
router.include_router(reports_router, prefix="/reports", tags=["Reportes"])
router.include_router(admin_payouts_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_mandados_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_dashboard_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_delivery_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_surcharges_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_chat_router, prefix="/admin/chat", tags=["Administración"])
router.include_router(admin_orders_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_audit_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_receipts_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_transfers_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_incidents_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_restaurants_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_security_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_users_router, prefix="/admin/users", tags=["Usuarios"])
router.include_router(admin_online_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_agenda_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_lodging_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_coupons_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_memberships_router, prefix="/admin", tags=["Administración"])
router.include_router(admin_recargas_router, prefix="/admin", tags=["Recargas"])
router.include_router(recargas_router, prefix="/recargas", tags=["Recargas"])
router.include_router(agenda_router, prefix="/agenda", tags=["Agenda"])
router.include_router(rentals_router, prefix="/rentals", tags=["Rentas"])
router.include_router(lodging_router, prefix="/lodging", tags=["Alojamiento"])
router.include_router(restaurant_registration_router, prefix="/restaurant-registration", tags=["Restaurantes"])
router.include_router(team_router, prefix="/restaurants/{restaurant_id}/team", tags=["Restaurantes"])
router.include_router(business_coupons_router, prefix="/restaurants", tags=["Cupones"])
router.include_router(analytics_router, prefix="/analytics", tags=["Analítica"])
router.include_router(verification_router, prefix="/verification", tags=["Verificación"])
router.include_router(
    admin_verifications_router, prefix="/admin", tags=["Administración"]
)
router.include_router(debug_router, prefix="/debug", tags=["Diagnóstico"])

