# Pruebas en producción · Mejoras del 29 de diciembre de 2026

- **Producción:** https://tupedidojr.com
- **Commit desplegado:** `0823f4e`
- **Migración:** `121` (`alembic current`: `121 (head)`)
- **Salud:** `/health` → `{"status":"ok","app":"TuPedidoJR"}`
- **Suite de pruebas:** `716 passed`

## Mejoras verificadas

1. Alertas de demora con ETA dinámico (cliente, negocio y repartidor).
2. Reasignación de pedidos activos entre repartidores.
3. Días de cierre y vacaciones programadas del negocio.
4. Resumen semanal con comparativa y cancelaciones, por correo y push.
5. Validación de ubicación al confirmar la entrega (geocerca).
6. Landing actualizada y manuales publicados.

## Resultados de las pruebas en producción

Se crearon temporalmente en producción un negocio, 5 usuarios (admin, dueño, cliente y 2 repartidores) y 7 pedidos de prueba. Al terminar se eliminó todo y se verificó que el negocio de prueba ya no existe (`404`).

| Prueba | Resultado | Evidencia |
|---|---|---|
| Crear cierre de vacaciones (29–30 dic, motivo “Vacaciones”) | `201`, aparece en la lista de cierres | Captura 01 |
| Estado del negocio con cierre activo | `is_open_now=false`, `closure_active=true`, mensaje “Cerrado por Vacaciones hasta el 30/12.” | Capturas 01 y 02 |
| Página pública del negocio | Muestra “Cerrado” y “Cerrado por Vacaciones hasta el 30/12.” | Captura 02 |
| Intento de crear pedido con el negocio cerrado | Bloqueado con `409`: “El negocio está cerrado. Cerrado por Vacaciones hasta el 30/12.” | — |
| Eliminar cierre | `204`; el negocio vuelve a `is_open_now=true` | — |
| Reasignar pedido activo del repartidor A al repartidor B | `200`; el pedido queda con el repartidor B y el monitor lo muestra con B | Captura 03 |
| Registro de auditoría de la reasignación | Evento `order.reassign_courier` con repartidor anterior/nuevo y pedido | — |
| Validar entrega desde lejos (geocerca) | `400`: “Estás a 8826 m de la dirección de entrega. Debes estar a menos de 250 m para confirmar la entrega.” | Captura 05 |
| Confirmar entrega cerca de la dirección | Entrega completada; toast “Pedido entregado. Cambio: $75” y pedido marcado como Entregado | Captura 06 |
| Alerta de demora automática | El loop marcó el pedido con `delay_alert_at` antes de la ejecución manual | — |
| Contenido de las alertas de demora | 3 avisos: cliente, negocio y repartidor, con nueva ETA (~8 min); sin duplicados al repetir la revisión | — |
| Resumen semanal (correo) | Correo capturado con 2 pedidos, ventas $150.00 (+50% vs. semana anterior), 1 cancelación y producto top “Café de ejemplo” | Captura 07 |
| Resumen semanal (push) | Notificación capturada: “QA Pruebas Mejoras: 2 pedido(s) · ventas $150.00 (+50% vs. semana anterior) · cancelaciones 1.” | — |
| Configuración del administrador | Nuevas opciones visibles: alertas de demora, margen, validar ubicación, radio (0.25 km) y resumen semanal por push | Captura 04 |
| Landing actualizada | Se muestran las nuevas funciones para clientes, negocios y repartidores | Capturas 08 y 09 |
| Manuales publicados | Restaurante, Repartidor, Admin, Cliente y Pedidos contienen las secciones nuevas | — |
| Limpieza de datos de prueba | Eliminados 5 usuarios, 7 pedidos y el negocio temporal; ficha pública responde `404` | — |

### Alertas de demora capturadas en producción

- **Cliente:** “Tu pedido se retrasa” → “Tu pedido #4e2f3ad2 se retrasa. Nueva hora estimada: ~8 min.”
- **Negocio:** “Pedido retrasado” → “#4E2F3AD2: el pedido se retrasa. Nueva hora estimada: ~8 min.”
- **Repartidor:** “Pedido retrasado” → “#4e2f3ad2: el cliente espera. Nueva hora estimada: ~8 min.”

### Resumen semanal (push capturado)

- **Título:** Tu resumen semanal
- **Cuerpo:** QA Pruebas Mejoras: 2 pedido(s) · ventas $150.00 (+50% vs. semana anterior) · cancelaciones 1.
- **Estilo:** verde (ventas iguales o mayores que la semana anterior).

## Capturas de pantalla

### 01. Perfil del negocio: días de cierre y vacaciones

![Cierres y vacaciones en el perfil del negocio](evidencias_mejoras_2026-12-29/01_cierres_perfil.png)

### 02. Página pública del negocio cerrado por vacaciones

![Negocio cerrado por vacaciones en la página pública](evidencias_mejoras_2026-12-29/02_negocio_cerrado.png)

### 03. Monitor de reparto: pedidos activos y reasignación

![Monitor de reparto con pedidos activos asignados](evidencias_mejoras_2026-12-29/03_monitor_reasignacion.png)

### 04. Configuración: alertas de demora, geocerca y resumen semanal por push

![Configuración de reparto y resumen semanal](evidencias_mejoras_2026-12-29/04_configuracion_reparto.png)

### 05. Geocerca: error al intentar entregar desde lejos

![Error de geocerca al confirmar entrega lejos de la dirección](evidencias_mejoras_2026-12-29/05_geocerca_error.png)

### 06. Entrega confirmada dentro del radio permitido

![Pedido entregado correctamente dentro de la geocerca](evidencias_mejoras_2026-12-29/06_geocerca_entrega_ok.png)

### 07. Vista previa del correo de resumen semanal

![Vista previa del correo de resumen semanal](evidencias_mejoras_2026-12-29/07_resumen_semanal_email.png)

### 08. Landing: sección de negocios actualizada

![Landing actualizada para negocios](evidencias_mejoras_2026-12-29/08_landing_negocios.png)

### 09. Landing: sección de repartidores actualizada

![Landing actualizada para repartidores](evidencias_mejoras_2026-12-29/09_landing_repartidores.png)

## Notas

- Los avisos push de las pruebas se capturaron con el servicio de notificaciones interceptado para no enviar notificaciones reales a usuarios de prueba sin tokens; el loop automático de demora sí se ejecutó en producción y marcó el pedido de prueba.
- La vista previa del correo se generó con el HTML real del servicio de resumen semanal; el logo se incrustó solo para la captura local.
- Todos los datos temporales de producción fueron eliminados al finalizar.
