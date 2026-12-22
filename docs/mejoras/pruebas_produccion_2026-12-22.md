# Pruebas controladas en producción — 2026-12-22

## Entorno y versión validada

- URL: `https://tupedidojr.com`
- Commit final: `3debe2b` (incluye `c9bc07d`, pausa temporal de ventas).
- Migración de base de datos: **119 (head)**.
- Salud del servicio: `GET /health` → `200` con `{"status":"ok","app":"TuPedidoJR"}`.
- Suite local completa: **689 pruebas aprobadas** antes del último ajuste visual
  de onboarding.
- Ajuste final de onboarding (mensaje de pausa): pruebas dirigidas
  `test_sales_pause.py` + `test_business_onboarding.py` → **6 aprobadas**.
- Datos temporales: usuarios, negocios, productos, cupón, pedidos y
  repartidor de prueba creados exclusivamente para QA y eliminados al
  terminar.

## Resultado general

- **Pruebas E2E por API en producción: 35/35 aprobadas.**
- **Pruebas visuales en navegador: aprobadas** (panel del negocio, modal de
  pausa, banner, reanudación y carrito bloqueado).
- **Limpieza final verificada:** `0` usuarios QA, `0` negocios QA y `0`
  pedidos QA remanentes en producción.

## Flujos API ejecutados en producción

### Salud y publicación

1. `GET /health` → `200`, estado `ok`.
2. Página principal pública → `200`, contiene la marca TuPedidoJR.

### Preparación de datos y negocio

3. Alta de 5 usuarios temporales (owner, manager, staff, cliente y
   repartidor), 3 negocios temporales y 1 repartidor.
4. Login de los 5 roles con token válido.
5. Alta de categorías y productos por API del negocio (3 productos base y
   1 complemento con `is_upsell=true`).
6. Creación de cupón del negocio (`10%`, mínimo $50, usos limitados).
7. Validación del cupón como cliente: descuento calculado correctamente
   (`$10` sobre `$100`).

### Pedido normal, cupón, preparación, reparto y entrega

8. Creación de pedido a domicilio con cupón y pago en efectivo:
   - Subtotal `$100.00`.
   - Descuento `$10.00`.
   - Envío `$25.00`.
   - Total `$120.00`.
   - Estado inicial `pending`.
9. Creación de pedido para recoger antes de la pausa (total `$55.00`).
10. Negocio cambia el pedido: `preparing → ready`.
11. Repartidor acepta el pedido y consulta la ruta real:
    - Fuente `osrm`.
    - Distancia `2.34 km`.
    - `46` puntos de geometría.
    - Paradas `pickup → delivery`.
12. Repartidor actualiza ubicación y el cliente consulta tracking.
13. Repartidor recolecta (`picked_up`), recalcula ruta y confirma entrega
    (`delivered`):
    - Ruta posterior a recolección con una sola parada (`delivery`).
14. Panel del negocio y detalle del cliente muestran el pedido entregado.
15. “Volver a pedir” reconstruye el pedido con el menú actual.
16. Favoritos: agregar y listar negocio correctamente.

### Pausa temporal de ventas

17. Permisos:
    - Cliente intenta pausar → `403`.
    - Staff intenta pausar → `403`.
18. Manager pausa el negocio durante 60 minutos con motivo
    “QA prueba temporal” → `200`; devuelve `sales_paused=true`, hora de
    reanudación y mensaje.
19. `GET /restaurants/{id}/open-status` y detalle del negocio muestran
    `sales_paused=true`, `is_open_now=false` y mensaje de pausa.
20. Listado público:
    - El negocio aparece con `sales_paused=true` y `is_open_now=false`.
    - El filtro `open_now=true` excluye al negocio pausado.
21. Página pública `/r/{slug}` muestra badge “Pausado temporalmente” y el
    mensaje “Ventas pausadas temporalmente…”.
22. Favoritos del cliente muestran el negocio como pausado.
23. La pausa bloquea pedidos nuevos:
    - Pedido normal a domicilio → `409`.
    - Pedido programado → `409`.
    - Pedido para recoger → `409`.
    - Pedido multinegocio con el negocio pausado → `409`.
    - “Volver a pedir” → `400`.
24. Un pedido existente sigue su curso durante la pausa: el negocio lo pasa
    de `preparing` a `ready` correctamente.
25. Reactivación automática:
    - Se simula el vencimiento de la pausa.
    - `open-status` devuelve `sales_paused=false`, `is_open_now=true`.
    - Se permite crear un pedido nuevo y luego se cancela correctamente.
26. Pausa manual sin fecha límite:
    - `sales_paused=true`, `sales_paused_until=null`.
    - Staff intenta reanudar → `403`.
    - Owner reanuda → `200`, estado abierto.
    - Se permite crear un pedido nuevo y luego se cancela correctamente.
27. Pedido nuevo después de reanudar: permitido.

### Pedido multinegocio

28. Preview con 3 negocios:
    - Subtotal `$180.00`.
    - Envío `$48.00` (base por distancia `$28.00` + `$10.00` + `$10.00`).
    - Servicio `$5.00`.
    - Total `$233.00`.
29. Creación de pedido multinegocio con 2 negocios:
    - Subtotal `$110.00`.
    - Envío `$38.00` (base por distancia `$28.00` + `$10.00`).
    - Total `$153.00`.
30. Cliente consulta el grupo creado.
31. Negocios marcan sus subpedidos `preparing → ready`.
32. Repartidor:
    - Ve el grupo disponible.
    - Acepta el grupo completo.
    - Consulta ruta multinegocio: fuente `osrm`, `4.26 km`, `84` puntos,
      paradas `pickup → pickup → delivery`.

### Crecimiento

33. El producto complemento aparece en el menú con `is_upsell=true`.

## Pruebas visuales en navegador

### Evidencias visuales

Capturas tomadas en producción sobre la versión final del código, con un
negocio temporal de QA:

**1. Modal para pausar ventas**

![Modal Pausar ventas](evidencias_pruebas_2026-12-22/01-modal-pausar-ventas.png)

**2. Panel del negocio con ventas pausadas y acceso para reanudar**

![Panel del negocio pausado](evidencias_pruebas_2026-12-22/02-panel-negocio-pausado.png)

**3. Menú del cliente con el negocio pausado**

![Menú del cliente con negocio pausado](evidencias_pruebas_2026-12-22/03-menu-cliente-pausado.png)

**4. Carrito del cliente con aviso de pausa y compra bloqueada**

![Carrito con alerta de pausa](evidencias_pruebas_2026-12-22/04-carrito-alerta-pausa.png)

**5. Botón de confirmar pedido deshabilitado en el carrito**

![Botón de confirmar pedido deshabilitado](evidencias_pruebas_2026-12-22/05-carrito-boton-deshabilitado.png)

### Detalle de las pruebas visuales

Se usó un negocio temporal y sesiones de owner y cliente en el navegador
real contra producción:

1. Panel del negocio muestra el botón **“Pausar ventas”**.
2. Al pulsarlo se abre el modal con:
   - 30 minutos, 1 hora, 2 horas, 4 horas y “Hasta que yo lo reactive”.
   - Motivo opcional (Mucha demanda, Sin ingredientes, Falta de personal,
     Otro).
3. Se pausó 30 minutos con motivo “Mucha demanda”.
4. El modal se cerró y el panel mostró:
   - Badge **“Pausado”**.
   - Banner con mensaje y hora de regreso.
   - Nota de que los pedidos existentes siguen su curso.
   - Botón **“Reanudar ventas ahora”**.
5. Se pulsó **“Reanudar ventas ahora”**, se aceptó la confirmación y el
   panel volvió al estado abierto con el botón **“Pausar ventas”**.
6. Carrito del cliente con un producto del negocio pausado:
   - Mostró alerta: “QA Pausa A: Ventas pausadas temporalmente…”.
   - Botón **“Confirmar pedido”** deshabilitado y con texto
     **“Ventas pausadas temporalmente”**.
7. Menú del cliente del negocio pausado:
   - Badge **“Pausado”**.
   - Mensaje de pausa visible.
   - Sin controles para agregar ni personalizar productos.

### Hallazgo corregido durante las pruebas

- El checklist de onboarding seguía mostrando “Tu negocio está publicado y
  abierto” mientras el negocio estaba pausado.
- Se corrigió en `backend/app/services/onboarding_service.py` para mostrar
  el mensaje de pausa y se agregó cobertura en `test_sales_pause.py`.
- Commit: `3debe2b`, desplegado y verificado con pruebas dirigidas.

## Limpieza de datos temporales

- Tag de la corrida API final: `20261222145337`.
- Datos creados: 5 usuarios, 3 negocios, 6 pedidos y 1 grupo multinegocio.
- Resultado de limpieza:
  `{"deleted": true, "users": 5, "restaurants": 3, "orders": 6, "groups": 1}`.
- Fixture temporal para las capturas visuales: tag `20261222151229`
  (2 usuarios, 1 negocio, 0 pedidos); limpieza:
  `{"deleted": true, "users": 2, "restaurants": 1, "orders": 0}`.
- Verificación posterior en base de datos:
  `{"qa_users": 0, "qa_restaurants": 0, "qa_orders": 0}`.

## Flujos no ejecutados deliberadamente

Por depender de dinero real, terceros o canales externos, no se ejecutaron
pagos reales ni envíos reales:

- Transferencia bancaria real / validación Banxico con dinero real.
- Pagos con Mercado Pago (deshabilitado en producción).
- Recargas de tiempo aire reales.
- Envío real de correos, push notifications, WhatsApp o SMS.
- Reembolsos o cancelaciones con devolución de dinero real.
- Tareas programadas de recordatorios (carrito abandonado, reseñas,
  renovaciones) que dependen del paso del tiempo.

## Conclusión

Los flujos críticos de producción relacionados con la pausa temporal de
ventas, pedidos normales, cupones, reparto, rutas reales, multinegocio,
“volver a pedir”, favoritos y la interfaz web quedaron verificados sin
errores. Los datos temporales fueron eliminados y no quedan cambios
pendientes por desplegar.
