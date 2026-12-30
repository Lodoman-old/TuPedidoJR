# Plan de mejoras de experiencia y recompra

Este documento lista las mejoras acordadas (sin incluir respaldos) y cómo se
implementarán. El carrito anónimo persistente ya quedó implementado como base
del punto 1.

## 1. Carrito abandonado

### Fase 1 — Base implementada

- Token anónimo `cart_token` (UUID) guardado en `localStorage` del dispositivo.
- Tabla `anonymous_carts` con carrito, negocio, teléfono, teléfono verificado,
  usuario vinculado y control de recordatorio.
- Endpoints públicos:
  - `GET /api/v1/cart/anonymous/{token}`
  - `PUT /api/v1/cart/anonymous/{token}`
  - `DELETE /api/v1/cart/anonymous/{token}`
  - `POST /api/v1/cart/anonymous/{token}/claim` (requiere sesión de invitado o registrada)
- `PUT /api/v1/profile/cart` sincroniza el carrito autenticado con
  `anonymous_carts` cuando el frontend envía `cart_token`.
- El carrito se restaura automáticamente al volver al mismo dispositivo aunque
  haya expirado el token de invitado de 24 horas.
- Al entrar como invitado o iniciar sesión se fusiona el carrito anónimo con el
  carrito del usuario, sin duplicar cantidades.
- En checkout de invitado se envía `cart_token` al guardar perfil y al verificar
  WhatsApp; el teléfono y su estado verificado quedan asociados al carrito.
- Al cerrar sesión se borra el carrito anónimo del dispositivo, pero el carrito
  guardado de una cuenta registrada se conserva en `user_carts`.

### Fase 2 — Recordatorios automáticos (implementado)

1. Loop en segundo plano cada 10 minutos (`cart_reminder_loop`).
2. Busca `anonymous_carts` con:
   - `payload` no vacío.
   - Última actividad entre `CART_REMINDER_IDLE_MIN` (45 min) y
     `CART_REMINDER_MAX_HOURS` (24 h).
   - `reminder_sent_at IS NULL`.
3. Elige canal:
   - Usuario registrado: push; si no hay push o falla, correo.
   - Invitado con push registrado: push.
   - Invitado con teléfono verificado: WhatsApp solo si existe consentimiento
     explícito (`whatsapp_opt_in`), plantilla aprobada de Meta y la opción
     `WHATSAPP_CART_REMINDER_ENABLED` activa; si no, se omite.
   - La plantilla de WhatsApp recibe 3 variables: nombre, negocio y enlace.
4. Envía un solo recordatorio por carrito y guarda `reminder_sent_at` y
   `reminder_channel`. Si el carrito se modifica de nuevo, se reinicia el
   control para permitir un recordatorio del nuevo abandono.
5. Enlace de recuperación `/web/cart?carrito=<token>` (el frontend guarda el
   token en `localStorage` y carga el carrito). El enlace sirve también en otro
   dispositivo/navegador.
6. Si el carrito se vacía o se convierte en pedido, se borra el registro y no se
   envía recordatorio. El checkout envía `cart_token` al crear pedidos normales
   o multinegocio para borrarlo también en el servidor.
7. Limpieza automática de carritos sin actividad por más de
   `CART_REMINDER_CLEANUP_DAYS` (30 días por defecto).
8. Configurable en **Configuración → Carrito abandonado**.

## 2. Reseñas automáticas post-entrega (implementado)

1. Migración 115: `review_requested_at`, `review_reminder_sent_at` y
   `review_points_awarded` en `orders`. Los pedidos entregados antes de esta
   función se marcan como procesados para no enviar avisos retroactivos.
2. Loop en segundo plano cada 10 minutos (`review_reminder_loop`) que busca
   pedidos entregados hace al menos `REVIEW_REMINDER_DELAY_MIN` (120 min) sin
   reseña previa y sin recordatorio procesado.
3. Envía push al cliente: “¿Cómo estuvo tu pedido? Califica a [negocio]”.
4. Si no hay push o falla y es usuario registrado, envía correo con el mismo
   enlace.
5. Enlace directo a `/web/orders/{id}#reviewSection`; el push abre ahí desde la
   app y el navegador.
6. Al crear la primera reseña del pedido se otorgan `LOYALTY_REVIEW_POINTS`
   (10 por defecto) una sola vez por pedido; la segunda reseña del mismo pedido
   ya no otorga puntos.
7. Las fotos existentes en `Review.photos` y el formulario actual se conservan.
8. No envía recordatorio a pedidos cancelados, no entregados, con reseña previa
   o invitados sin canal disponible.
9. Configurable en **Configuración → Reseñas** y **Configuración → Lealtad**.

## 3. Volver a pedir y favoritos (implementado)

### Volver a pedir

1. Nuevo endpoint `POST /api/v1/orders/{order_id}/reorder` (autenticado, solo
   dueño del pedido y solo pedidos entregados).
2. Lee `OrderItem` y `OrderItemOption` del pedido original.
3. Valida negocio activo y abierto, productos disponibles, stock y opciones
   actuales; devuelve:
   - `items`: productos actuales con opciones válidas.
   - `unavailable_items`: productos eliminados/agotados u opciones inválidas.
   - `restaurant_id` y `restaurant_name`.
4. El frontend muestra confirmación si hay productos no disponibles y carga el
   carrito resultante en `sessionStorage` y servidor; si todo está agotado,
   muestra el aviso sin modificar el carrito.
5. El precio se recalcula siempre con el menú actual, nunca con el precio
   histórico.
6. Botón “Volver a pedir” en historial de pedidos y detalle de pedido entregado.

### Favoritos

1. Migración 116: tabla `favorite_restaurants` (`user_id`, `restaurant_id`,
   timestamps, restricción única).
2. Endpoints:
   - `GET /api/v1/profile/favorites`
   - `POST /api/v1/profile/favorites/{restaurant_id}`
   - `DELETE /api/v1/profile/favorites/{restaurant_id}`
3. Corazón en tarjetas de negocios, detalle del negocio y página pública.
4. Sección “Tus favoritos” al inicio del listado de negocios.
5. Para invitados, el corazón pide iniciar sesión y guarda la intención en
   `localStorage` para aplicarla automáticamente al iniciar sesión o registrarse.

## 4. Pedido multinegocio (modelo aprobado)

### Reglas aprobadas

- Hasta **3 negocios diferentes** por pedido.
- Un solo repartidor para todo el pedido: varias recolecciones y una sola
  entrega en la dirección del cliente.
- **Una sola dirección de entrega** para todos los subpedidos.
- Solo negocios con reparto de **TuPedidoJR**; no mezclar negocios con reparto
  propio en la misma ruta durante la primera versión.
- Todos los negocios deben estar abiertos y dentro de la cobertura base
  (6 km). Si alguno está fuera, se aplica el extra por km actual o se bloquea el
  multinegocio en esa primera etapa.
- **Cobro de envío:**
  - Base calculada con la tarifa normal por distancia del negocio más lejano
    (`DELIVERY_BASE_FEE` + km adicionales sobre `DELIVERY_FREE_RADIUS_KM` si
    aplica).
  - **$10 extra por cada negocio adicional visitado** (2.º y 3.º), configurable
    desde ajustes (`MULTI_BUSINESS_EXTRA_FEE`, inicio sugerido: $10).
  - La cobertura máxima se valida con `DELIVERY_MAX_KM` (12 km), no con el
    radio de tarifa base.
  - El envío extra se destina completo al repartidor para compensar la parada
    adicional.
- **Costo por servicio:** $5 una sola vez por pedido padre, no por negocio.
- **Comisión del negocio:** $5 por cada negocio/subpedido, como hoy.
- **Un solo pago** por el total del pedido padre. Métodos permitidos:
  **transferencia SPEI o efectivo al recibir** (con un solo repartidor se cobra
  todo junto en la entrega). No se usará Mercado Pago para pedidos
  multinegocio.
- **Propina:** una propina general del pedido padre para el repartidor del
  grupo.
- **Membresía:**
  - El envío gratis cubre solo el **envío base hasta $25** por uso y consume un
    uso de envío.
  - Los extras por negocio adicional ($10 c/u) los paga el cliente.
  - El 5% de descuento aplica a los productos de todos los negocios, respetando
    el tope mensual de $20 (Plus) / $35 (Pro).
- **Cupones:** cada cupón aplica únicamente al subpedido del negocio al que
  pertenece.
- **Puntos y crédito de referidos:** se aplican al total del pedido padre y se
  distribuyen internamente para reportes.
- **Cancelaciones:** por subpedido. Si un negocio cancela, se recalcula el
  envío; si queda un solo negocio, el envío baja a $25. Si cancela el subpedido
  que lleva el envío base, la base se reasigna al negocio que queda. Si se
  cancelan todos, se reembolsa el total.
- **Experiencia:** el cliente ve un pedido padre con el estado de cada negocio;
  cada negocio ve solo su subpedido; chat y reseña por negocio/repartidor.
- Los pedidos actuales siguen funcionando igual: `parent_order_id` es nullable.

### Ejemplo con 3 negocios

| Concepto | Monto |
|---|---:|
| Tacos (Negocio A) | $200.00 |
| Bebidas (Negocio B) | $150.00 |
| Postres (Negocio C) | $100.00 |
| Envío base | $25.00 |
| Recolección adicional Negocio B | $10.00 |
| Recolección adicional Negocio C | $10.00 |
| Costo por servicio | $5.00 |
| **Total** | **$500.00** |

El repartidor recibe **$45 de envío** (+ propina). Cada negocio recibe su
subtotal menos su comisión de $5. La plataforma recibe las comisiones de los
tres negocios ($15) + costo por servicio ($5).

### Implementación técnica

1. **Pedido padre + subpedidos**
   - Nueva tabla `order_groups`: usuario, dirección/ubicación, método y estado
     de pago, subtotal, envío total, costo por servicio, propina, descuentos de
     plataforma, total, estado general, programación y notas.
   - `orders.parent_order_id` nullable + índice. Cada `Order` actual se convierte
     en un subpedido de un negocio.
2. **Reparto del envío en subpedidos**
   - Subpedido 1: `delivery_fee = $25` (base).
   - Subpedido 2: `delivery_fee = $10`.
   - Subpedido 3: `delivery_fee = $10`.
   - `delivery_earnings` igual al `delivery_fee` de cada subpedido; al sumarse,
     el repartidor recibe $45 usando la liquidación actual.
   - Al cancelar el subpedido con la base, se reasigna el envío base a otro
     subpedido activo y se recalcula el total.
3. **Asignación y operación del repartidor**
   - Asignar el mismo repartidor a todos los subpedidos usando
     `delivery_group_service.assign_orders_to_courier`.
   - El panel del repartidor muestra un grupo con la secuencia de recolecciones
     y una sola entrega.
   - Se marca la recolección por negocio y la entrega final del grupo.
4. **Pago**
   - Pago único en el pedido padre: transferencia SPEI con CEP/Banxico o
     efectivo al recibir.
   - Al aprobarse la transferencia, todos los subpedidos pasan a pagados y se
     envían a sus negocios. En efectivo, el repartidor cobra el total del padre
     en la entrega.
5. **Endpoints nuevos**
   - `POST /api/v1/multi-orders/preview`
   - `POST /api/v1/multi-orders`
   - `GET /api/v1/multi-orders`
   - `GET /api/v1/multi-orders/{group_id}`
   - Los endpoints actuales de `orders` siguen atendiendo subpedidos y pedidos
     de un solo negocio.
6. **Interfaz**
   - Carrito por secciones (un negocio por sección), máximo 3 negocios.
   - Resumen con envío base + extras, servicio único, membresía y cupones.
   - Pantalla de pedido padre con estado por negocio y seguimiento agrupado.
   - Historial mostrando el pedido padre con sus subpedidos.
7. **Reportes y liquidaciones**
   - Comisiones y pagos a negocios por subpedido, sin cambios en su lógica.
   - Costo por servicio se guarda en el padre y se incluye una sola vez en la
     reconciliación/admin.
8. **Configuración**
   - `MULTI_BUSINESS_ORDERS_ENABLED`
   - `MULTI_BUSINESS_MAX_BUSINESSES=3`
   - `MULTI_BUSINESS_EXTRA_FEE=10`

### Fases

- **Fase 0 (completada):** migración 112 con `order_groups` y
  `orders.parent_order_id`, modelos `OrderGroup`/`Order`, flags
  `MULTI_BUSINESS_*` en ajustes y pruebas de regresión. Sin cambios al flujo
  actual.
- **Fase 1 (completada):** backend con
  `POST /api/v1/multi-orders/preview`, `POST /api/v1/multi-orders`,
  `GET /api/v1/multi-orders`, `GET /api/v1/multi-orders/{id}`,
  `POST /api/v1/multi-orders/{id}/switch-to-cash`,
  `POST /api/v1/multi-orders/{id}/validate-transfer` y
  `POST /api/v1/multi-orders/{id}/validate-transfer-receipt`. Incluye cálculo
  de envío base + extras, servicio único, comisiones por subpedido, cupones por
  negocio, membresía (envío base + 5% global), inventario atómico, pagos
  únicamente por transferencia o efectivo, validación CEP/comprobante del padre,
  aprobación/rechazo en administración, reintentos CEP, expiración de
  transferencias y liberación de recursos al cancelar.
- **Fase 2 (completada):** carrito multinegocio con secciones por negocio y
  cupón por negocio, hasta 3 negocios, desglose de envío base + extras, costo
  por servicio único, checkout con dirección/notas/propina/puntos y pago único
  por transferencia o efectivo, pantalla de pedido padre con seguimiento por
  negocio y validación de transferencia, e historial de “Mis pedidos” mostrando
  el pedido múltiple como una sola tarjeta. La configuración pública de
  multinegocio se expone en `/api/v1/payments/config`.
- **Fase 3 (completada):** reparto agrupado para el repartidor
  (`available-groups`, `accept-group`, `deliver-group`), recolección por
  negocio, entrega final única del grupo, límite de servicios contando el grupo
  como un solo servicio, cancelación por subpedido con recálculo de envío
  base/extras, reasignación de cargos compartidos al nuevo subpedido primario,
  reembolsos por diferencia y sincronización del estado del pedido padre.
- **Fase 4:** pruebas integrales finales, activación controlada en producción y
  reutilización del pedido padre en pedidos grupales.

## 5. Pedido grupal / compartir carrito

### Fase 1 — Carrito compartido con pago del organizador

1. Tablas:
   - `group_carts`: token público, negocio, organizador, estado, cierre.
   - `group_cart_items`: participante, producto, opciones, cantidad.
   - `group_cart_members`: nombre del participante y token de acceso.
2. El organizador crea el grupo desde el negocio y comparte un enlace
   `/web/grupo/{token}` por WhatsApp.
3. Cada participante entra sin cuenta, agrega productos y ve el resumen; no puede
   cambiar productos de otros.
4. El organizador revisa el total y elige el pago: efectivo al recibir o
   transferencia. Él paga todo el pedido.
5. Los productos se agrupan por `menu_item_id`/opciones para descontar
   inventario correctamente.
6. Se reutilizan validaciones de cobertura, dirección, horario y pago actuales.
7. El grupo expira automáticamente si no se convierte en pedido después de un
   plazo configurable (por ejemplo 2 horas).

### Fase 2 — Pedido grupal multinegocio

1. El pedido grupal usa la misma estructura de pedido padre + subpedidos.
2. El organizador puede agregar hasta 3 negocios con la regla de envío base +
   $10 por negocio adicional.
3. Un solo pago del organizador por todo el grupo.

### Fase 3 — Pago dividido (opcional)

1. Cada participante paga su parte con transferencia; no se recomienda efectivo
   dividido porque el repartidor cobra una sola vez.
2. El pedido solo se confirma cuando todas las partes requeridas están pagadas.
3. Requiere conciliación por participante y política de cancelación/reembolso
   propia.

## 6. Renovación de membresía y ahorro visible (implementado)

1. Migración 117: `renewal_of_id` y `renewal_reminder_sent_at` en
   `user_memberships`.
2. Loop en segundo plano cada 6 horas (`membership_renewal_loop`) que busca
   membresías activas que vencen dentro de `MEMBERSHIP_RENEWAL_WINDOW_DAYS`
   (3 días por defecto) y aún no tienen aviso.
3. Envía push y correo con enlace a `/web/memberships` y resumen:
   - Envíos usados/restantes.
   - Descuento del 5% usado/restante.
   - Ahorro acumulado del periodo.
   - No envía aviso si ya existe una renovación programada o en revisión.
4. Botón “Renovar mi membresía”:
   - Permite compra anticipada cuando faltan 3 días o menos.
   - Solo permite renovar el mismo plan actual.
   - La nueva membresía inicia al terminar la actual y conserva el plan.
   - Si el pago queda en revisión, al aprobarse se calcula la fecha de inicio
     con base en el vencimiento de la membresía anterior.
   - Se sube comprobante igual que en la compra normal.
5. La tarjeta de membresía activa muestra:
   - “Has ahorrado $X con tu membresía”.
   - Desglose de envíos cubiertos y 5% aplicado.
   - Estado de renovación programada o en revisión.
6. El ahorro se calcula desde pedidos entregados y usos existentes por
   `membership_id`, sin duplicar datos.
7. Configurable en **Configuración → Membresías**.

## 7. Recargos temporales de reparto (implementado)

1. Migración 113: tabla `delivery_surcharges` y campos congelados en pedidos y
   pedidos padre (`surcharge_id`, `surcharge_label`, `surcharge_total`,
   `surcharge_courier`, `surcharge_platform`).
2. Activación manual desde **Admin → Configuración → Recargos por clima**:
   - Presets: Lluvia +$15 (2 h), Frío extremo +$10 (3 h), Operativo +$10 (1 h)
     y monto/duración personalizados.
   - Monto fijo en pesos enteros, sin centavos.
   - Un solo recargo vigente a la vez; se apaga solo al terminar su duración y
     se puede quitar manualmente.
   - Reparto **70% repartidor / 30% plataforma**, redondeado a pesos enteros
     con el .5 hacia abajo para el repartidor.
3. Reglas de cobro:
   - Solo pedidos nuevos con reparto de TuPedidoJR (no pick-up, no entrega
     propia, no pedidos programados, no retroactivo).
   - Se cobra una vez por pedido; en multinegocio queda en el pedido padre y en
     el subpedido primario.
   - La membresía no lo cubre.
   - Cancelación: se reembolsa junto con el pedido.
   - En efectivo el repartidor cobra el total y su deuda incluye la parte de la
     plataforma; en transferencia se le acredita su parte junto con su ganancia.
4. UI: línea visible en carrito/checkout, detalle de pedido y pedido padre;
   tarjetas del repartidor con su parte y desglose; reportes y CSV con recargos
   cobrados, parte repartidor y parte plataforma.

## 8. Pulido operativo multinegocio (implementado)

1. Monitor de reparto agrupa los subpedidos de un pedido padre en
   `waiting_groups`, mostrándolos como un solo pedido múltiple con sus negocios,
   total y tiempo de espera.
2. El administrador puede asignar el pedido múltiple completo desde el monitor;
   la asignación cuenta como un solo servicio activo y rechaza asignar solo
   algunos negocios del grupo.
3. La pantalla del pedido padre permite cancelar un negocio individual cuando
   el estado lo permite, recalculando envío y total.
4. Reportes y cortes validados con multinegocio: costo por servicio una sola
   vez, envíos y ganancia del repartidor sumados por subpedido y deuda de
   efectivo calculada sobre el total del grupo.

## 9. Crecimiento: venta cruzada, inventario y embudo (implementado)

1. **Venta cruzada / complementos:** migración 118 agrega `menu_items.is_upsell`.
   El negocio marca productos como complementos desde el editor de menú y el
   carrito (normal o multinegocio) muestra una vista previa de hasta 4 productos
   disponibles del mismo negocio y un botón “Ver todos los complementos” que
   abre un modal con buscador, filtro por categoría y carga de varios productos
   sin cerrar la ventana. Los productos con opciones se personalizan dentro del
   carrito sin redirigir al menú.
2. **Alertas de inventario:** al agotarse o bajar del umbral un producto se
   envía push al dueño y, si no hay push, correo con enlace al menú; aplica al
   descontar por pedido y al ajustar stock manualmente. El menú del negocio
   muestra un aviso con los productos en stock bajo o agotados.
3. **Panel de crecimiento:** la analítica suma recuperación de carritos
   recordados/recuperados, tasa de recuperación, pedidos y ahorro por
   membresía, membresías activas/renovaciones, búsquedas sin resultados más
   frecuentes y conversión entre etapas del embudo.

## 10. Navegación de ruta para repartidores (implementado)

1. `route_service.route_geometry` consulta OSRM con `overview=full` y
   `geometries=geojson` para obtener el trazo real por calles entre varias
   paradas; si OSRM falla, usa una línea recta de respaldo.
2. Nuevos endpoints del repartidor:
   - `GET /api/v1/delivery/orders/{order_id}/route`
   - `GET /api/v1/delivery/groups/{group_id}/route`
   Devuelven origen, paradas ordenadas, distancia, duración y geometría.
3. En pedidos multinegocio las recogidas se ordenan por cercanía desde la
   ubicación del repartidor y la entrega queda al final.
4. El panel del repartidor agrega “Ver ruta” en pedidos y grupos activos:
   - Mapa Leaflet con la ruta real, marcador de ubicación y paradas numeradas.
   - Lista de paradas con dirección.
   - Botón para abrir la ruta completa en Google Maps.
   - Botón de navegación a la siguiente parada y a cada parada en Waze.
5. Al recoger o entregar, la ruta se cierra y se recalcula al abrirla de nuevo
   con las paradas pendientes.

## 11. Pausa temporal de ventas (implementado)

1. Migración 119 agrega a `restaurants`: `sales_paused_at`,
   `sales_paused_until` y `sales_pause_reason`. Una pausa con
   `sales_paused_until` nulo queda activa hasta reactivación manual.
2. El estado efectivo se calcula en `schedule_service`: al vencer la hora, el
   negocio se considera reactivado automáticamente sin job adicional y
   respetando su horario normal.
3. Endpoints de administración del negocio:
   - `POST /api/v1/restaurants/{id}/sales-pause` con duración opcional
     (5–720 minutos) y motivo opcional.
   - `POST /api/v1/restaurants/{id}/sales-resume`.
   Solo owner/manager o administrador pueden usarlos.
4. La pausa bloquea pedidos nuevos normales, programados, con cita,
   multinegocio, “volver a pedir” y checkouts con carrito viejo; los pedidos
   ya aceptados siguen su curso.
5. El panel del negocio muestra “Pausar ventas” / “Reanudar ventas ahora”,
   con modal de duración (30 min, 1 h, 2 h, 4 h o manual) y motivo. La
   pantalla de pedidos muestra el aviso activo con acceso rápido para
   reanudar.
6. Cliente: listado, detalle, página pública y carrito muestran “Pausado
   temporalmente” con hora de regreso y bloquean la compra del negocio
   pausado.

## 12. Rutas para envíos y mandados y ficha imprimible (implementado)

1. Endpoints `GET /api/v1/delivery/shipments/{id}/route` y
   `GET /api/v1/delivery/mandados/{id}/route` reutilizan el cálculo de rutas
   del repartidor. En envíos muestran negocio → cliente; en mandados,
   tienda de compra → cliente cuando la tienda está confirmada.
2. El panel del repartidor agrega “Ver ruta” en envíos activos y mandados
   con tienda confirmada.
3. Ficha imprimible de envíos: `GET /api/v1/restaurants/{store_id}/shipments/{shipment_id}/label`
   devuelve datos del envío y un QR de seguimiento (PNG en base64). El panel
   del negocio imprime la ficha con folio ENV-, destinatario, dirección,
   referencias, paquete, cobro contra entrega (o “ya pagado”) y link de
   seguimiento, sin imprimir los códigos de recolección/entrega.

## 13. Alertas y respuestas rápidas de reseñas (implementado)

1. Migración 120 agrega `attended_at` y `attended_by` a `reviews` y
   `lodging_reviews`.
2. Al crear una reseña de pedido o de estancia se envía un aviso push al
   dueño y encargados: “Nueva reseña”, “Reseña de 3★” o “Reseña baja” (rojo
   si es de 2★ o menos), con enlace a la sección de reseñas del negocio.
   La página del negocio también detecta reseñas nuevas y avisa en pantalla.
3. Endpoints `POST /api/v1/reviews/{id}/attend`, `DELETE /api/v1/reviews/{id}/attend`
   y sus equivalentes de alojamiento marcan o reabren la reseña. Responder
   también la marca como atendida.
4. La sección “Opiniones de clientes” agrega filtros (Todas, Por atender,
   Sin responder, Bajas ≤3★, Atendidas), etiquetas de estado, alerta de
   reseñas bajas sin atender y respuestas rápidas sugeridas según la
   calificación.

## 14. Rutas agrupadas para el repartidor (implementado)

1. `POST /api/v1/delivery/accept-batch` acepta varios pedidos disponibles en
   una sola operación (todo o nada). Valida disponibilidad, límite de
   servicios activos, modo de reparto y vencimiento de aprobación; aplica
   el bono por pedido y la prima de hora pico igual que la aceptación
   individual.
2. `GET /api/v1/delivery/route/grouped` combina todos los servicios activos
   del repartidor (pedidos, pedidos múltiples, envíos y mandados) en una
   ruta única. Ordena las paradas por cercanía desde la ubicación del
   repartidor respetando que cada recogida/compra ocurra antes de su
   entrega; omite mandados sin tienda confirmada y devuelve avisos.
3. El panel del repartidor agrega casillas “Incluir en viaje”, botón
   “Aceptar seleccionados (N)” y “Seleccionar todos” en Disponibles, y
   “Ver ruta agrupada” en Mis repartos, Mandados y Envíos, usando el mismo
   modal de mapa con Google Maps y Waze.

## 15. Alertas de demora, reasignación, cierres, validación de ubicación y resumen semanal (implementado)

1. Migración 121 agrega la tabla `restaurant_closures` (cierres y
   vacaciones programadas) y `orders.delay_alert_at` para no repetir avisos.
2. **Días de cierre y vacaciones:** endpoints
   `GET/POST /api/v1/restaurants/{id}/closures` y
   `DELETE /api/v1/restaurants/{id}/closures/{closure_id}`. El estado del
   negocio (`restaurant_open_state`, `open_state_map` y `schedule_state_at`)
   considera los cierres: el negocio aparece cerrado con el motivo y se
   bloquean pedidos nuevos, programados, multinegocio y “volver a pedir”.
   El perfil del negocio permite agregar y quitar cierres.
3. **Validación de ubicación al entregar:** `geofence_service` valida que el
   repartidor esté dentro del radio configurado (`DELIVERY_GEOFENCE_ENABLED`,
   `DELIVERY_GEOFENCE_RADIUS_KM`, 0.25 km por defecto) al confirmar entregas
   de pedidos, pedidos múltiples, envíos y mandados. El panel del repartidor
   envía la ubicación actual; si está lejos o sin ubicación, se rechaza con
   un mensaje claro.
4. **Reasignar pedidos activos:** `POST /api/v1/admin/orders/{id}/reassign-courier`
   cambia un pedido activo (o su pedido múltiple completo) a otro repartidor
   disponible con cupo. Actualiza `current_order_id`, registra
   `order.reassign_courier` en auditoría y envía avisos push al repartidor
   anterior, al nuevo y al cliente. El monitor de reparto agrega la tarjeta
   “Pedidos activos asignados”.
5. **Alertas de demora:** loop `delay_alert_loop` cada 2 minutos. Cuando un
   pedido supera su hora prometida más `DELAY_ALERT_GRACE_MIN`, envía push al
   cliente (“Tu pedido se retrasa” con nueva ETA), al negocio (“Pedido
   retrasado”) y al repartidor asignado, una sola vez por servicio
   (`delay_alert_at`). `DELAY_ALERT_ENABLED` permite desactivarlo.
6. **Resumen semanal:** el correo existente de cada lunes ahora incluye
   comparación de ventas y pedidos contra la semana anterior y cancelaciones;
   además envía una notificación push al dueño y encargados
   (`BUSINESS_SUMMARY_PUSH_ENABLED`).
7. Configuración nueva en **Comisiones y ajustes**: `DELAY_ALERT_ENABLED`,
   `DELAY_ALERT_GRACE_MIN`, `DELIVERY_GEOFENCE_ENABLED`,
   `DELIVERY_GEOFENCE_RADIUS_KM` y `BUSINESS_SUMMARY_PUSH_ENABLED`.

## Orden sugerido de implementación

1. Pedido multinegocio (modelo aprobado): Fase 0, Fase 1 y Fase 2.
2. Recargos temporales de reparto (implementado).
3. Carrito abandonado Fase 2 (recordatorios automáticos).
4. Reseñas automáticas post-entrega.
5. Volver a pedir + favoritos.
6. Renovación de membresía y ahorro visible.
7. Pedido grupal Fase 1, Fase 2 y Fase 3 (solo si hay demanda).
