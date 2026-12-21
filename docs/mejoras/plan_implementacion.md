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

### Fase 2 — Recordatorios automáticos (pendiente)

1. Loop en segundo plano cada 10–15 minutos.
2. Buscar `anonymous_carts` con:
   - `payload` no vacío.
   - Última actividad entre 45 minutos y 24 horas.
   - `reminder_sent_at IS NULL`.
3. Elegir canal:
   - Usuario registrado: push y/o correo.
   - Invitado con push registrado: push.
   - Invitado con teléfono verificado: WhatsApp solo si existe plantilla
     aprobada de Meta y consentimiento; si no, omitir.
4. Enviar un solo recordatorio por carrito y guardar `reminder_sent_at`.
5. Enlace de recuperación `/web/cart?carrito=<token>` (el frontend guarda el
   token en `localStorage` y carga el carrito). El enlace sirve también en otro
   dispositivo/navegador.
6. Si el carrito se vacía o se convierte en pedido, se borra el registro y no se
   envía recordatorio.

## 2. Reseñas automáticas post-entrega

1. Migración: agregar `review_requested_at` y `review_reminder_sent_at` a
   `orders` (o tabla de control equivalente).
2. Al cambiar un pedido a `delivered`, programar una tarea que a las 2 horas
   revise si el pedido no tiene reseña.
3. Enviar push al cliente: “¿Cómo estuvo tu pedido? Califica a [negocio]”.
4. Si no tiene push y es usuario registrado, enviar correo.
5. Enlace directo a `/web/orders/{id}#reviewSection`.
6. Al crear la primera reseña del pedido, otorgar puntos de lealtad
   configurables desde ajustes.
7. Las fotos ya existen en el modelo `Review.photos` y en la API; solo se
   habilitará/ajustará la subida desde el formulario si hace falta.
8. No enviar recordatorio a pedidos cancelados, reembolsados o con reseña previa.

## 3. Volver a pedir y favoritos

### Volver a pedir

1. Nuevo endpoint `POST /api/v1/orders/{order_id}/reorder` (autenticado, solo
   dueño del pedido).
2. Leer `OrderItem` y `OrderItemOption` del pedido original.
3. Validar negocio activo, abierto y productos disponibles; devolver:
   - `items`: productos actuales con opciones válidas.
   - `unavailable_items`: productos eliminados/agotados.
   - `restaurant_id`.
4. El frontend muestra confirmación si hay productos no disponibles y carga el
   carrito resultante en `sessionStorage` y servidor.
5. El precio se recalcula siempre con el menú actual, nunca con el precio
   histórico.
6. Botón “Volver a pedir” en historial de pedidos y detalle de pedido entregado.

### Favoritos

1. Nueva tabla `favorite_restaurants` (`user_id`, `restaurant_id`, timestamps,
   restricción única).
2. Endpoints:
   - `GET /api/v1/profile/favorites`
   - `POST /api/v1/profile/favorites/{restaurant_id}`
   - `DELETE /api/v1/profile/favorites/{restaurant_id}`
3. Corazón en tarjetas de negocios y en la página pública del negocio.
4. Sección “Tus favoritos” al inicio del listado de negocios.
5. Para invitados, el corazón pide iniciar sesión o guarda la intención para
   aplicarla después de registrarse.

## 4. Pedido grupal / compartir carrito

### Fase 1 — Carrito compartido con pago del organizador

1. Tablas:
   - `group_carts`: token público, negocio, organizador, estado, cierre.
   - `group_cart_items`: participante, producto, opciones, cantidad.
   - `group_cart_members`: nombre del participante y token de acceso.
2. El organizador crea el grupo desde el negocio y comparte un enlace
   `/web/grupo/{token}` por WhatsApp.
3. Cada participante entra sin cuenta, agrega productos al mismo negocio y ve el
   resumen; no puede cambiar productos de otros.
4. El organizador revisa el total y convierte el grupo en pedido normal. Los
   productos se agrupan por `menu_item_id`/opciones para descontar inventario
   correctamente.
5. Se reutilizan validaciones de cobertura, dirección, horario y pago actuales.
6. El grupo expira automáticamente si no se convierte en pedido después de un
   plazo configurable (por ejemplo 2 horas).

### Fase 2 — Pago dividido (opcional)

1. Cada participante paga su parte con transferencia/efectivo o Mercado Pago.
2. El pedido solo se confirma cuando todas las partes requeridas están pagadas.
3. Requiere conciliación por participante y política de cancelación/reembolso
   propia.

## 5. Renovación de membresía y ahorro visible

1. Loop diario que busque membresías activas que venzan en 3 días.
2. Enviar push y correo con enlace a `/web/memberships` y resumen:
   - Envíos usados/restantes.
   - Descuento del 5% usado/restante.
   - Ahorro acumulado del periodo.
3. Botón “Renovar mi membresía”:
   - Permitir compra anticipada cuando falten 3 días o menos.
   - Si se compra antes de vencer, la nueva membresía inicia al terminar la
     actual y conserva el mismo plan.
   - Se sube comprobante igual que en la compra normal.
4. En la tarjeta de membresía activa mostrar:
   - “Has ahorrado $X con tu membresía”.
   - Desglose de envíos cubiertos y 5% aplicado.
5. Agregar campos/consulta de ahorro acumulado por `membership_id` sin duplicar
   datos: se calcula desde pedidos y usos existentes.

## Orden sugerido de implementación

1. Carrito abandonado Fase 2 (recordatorios y enlace de recuperación).
2. Reseñas automáticas post-entrega.
3. Volver a pedir + favoritos.
4. Renovación de membresía y ahorro visible.
5. Pedido grupal Fase 1.
6. Pedido grupal Fase 2 (solo si hay demanda).
