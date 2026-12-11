# Simulación de carga — 11 de diciembre de 2026

## Entorno

- Servidor de producción: 4 vCPU, 15 GB RAM.
- Backend: un solo proceso Uvicorn.
- Base de datos: PostgreSQL/PostGIS en contenedor.
- La carga se generó desde un contenedor temporal en el mismo servidor,
  llamando a `http://127.0.0.1:8000` para medir el backend sin pasar por internet.

## Datos de prueba

- 6 negocios activos.
- 30 clientes.
- 8 repartidores disponibles.
- 1 administrador.
- 3 productos por negocio.
- Todos los datos se eliminaron al terminar y se verificó que quedaran en cero.

## Resultados

| Fase | Solicitudes | p50 | p95 | p99 | Máx | Errores |
|---|---:|---:|---:|---:|---:|---:|
| Inicio de sesión concurrente | 40 | 9,517 ms | 10,307 ms | 10,309 ms | 10,309 ms | 0 |
| Crear pedidos | 120 | 1,524 ms | 2,148 ms | 2,419 ms | 3,091 ms | 0 |
| Marcar pedidos listos | 80 | 324 ms | 927 ms | 1,336 ms | 1,368 ms | 0 |
| Consultar pedidos disponibles (repartidor) | 8 | 1,329 ms | 2,665 ms | 2,665 ms | 2,665 ms | 0 |
| Aceptar pedidos | 40 | 33 ms | 43 ms | 56 ms | 56 ms | 0 |
| Recoger pedidos | 20 | 37 ms | 49 ms | 50 ms | 50 ms | 0 |
| Entregar pedidos | 10 | 33 ms | 50 ms | 50 ms | 50 ms | 0 |
| Enviar mensajes de chat | 156 | 176 ms | 354 ms | 440 ms | 476 ms | 0 |
| Leer conversaciones | 40 | 143 ms | 269 ms | 392 ms | 392 ms | 0 |
| Lectura concurrente (30 s, 20 trabajadores) | 376 | 920 ms | 6,663 ms | 7,585 ms | 8,832 ms | 0 |

## Recursos durante la prueba

- CPU del backend: promedio **97 %**, máximo **159 %** (Docker mide respecto a un núcleo).
- CPU de PostgreSQL: promedio **13 %**, máximo **37 %**.
- Memoria del backend: máximo **238 MB**.
- Conexiones a PostgreSQL: máximo **16**.
- No hubo errores HTTP ni excepciones.

## Lectura de los resultados

1. **No hubo fallos funcionales.** Los 120 pedidos, 80 cambios de estado,
   40 aceptaciones, 20 recogidas, 10 entregas y 156 mensajes respondieron
   con el código esperado.
2. **El cuello de botella es el backend, no la base de datos.**
   PostgreSQL se mantuvo por debajo del 40 % de CPU mientras el backend
   llegó al 100 % de un núcleo.
3. **Un solo proceso Uvicorn limita la capacidad.** El servidor tiene 4 núcleos,
   pero la aplicación usa prácticamente uno. Por eso las lecturas concurrentes
   suben a p95 de 6.6 s y p99 de 7.6 s.
4. **Los inicios de sesión simultáneos son caros.** 40 logins concurrentes
   tardaron alrededor de 10 s por el costo del hash de contraseña.
5. **Crear pedidos tarda ~1.5 s de mediana** bajo 15 solicitudes simultáneas.
   Es aceptable para una acción humana, pero conviene optimizarlo antes de crecer.
6. **La consulta de pedidos disponibles para repartidor es pesada**
   (p95 de 2.7 s con solo 8 solicitudes). Es candidata a índices o caché.
7. **El chat respondió bien** para el volumen probado: envío p95 de 354 ms y
   lectura p95 de 269 ms.
8. **La base de datos y la memoria están sanas** para este volumen.

## Capacidad estimada

Con un solo proceso:

- Lectura concurrente sostenida: alrededor de **12.5 solicitudes por segundo**
  con 20 trabajadores, pero con latencias altas en la cola.
- Para una buena experiencia (p95 menor a 500 ms), conviene mantener
  **menos de 10–15 usuarios concurrentes** haciendo operaciones pesadas.
- Los pedidos y chats funcionan, pero el margen se agota rápido si se suman
  muchas lecturas del monitor, listados y conversaciones al mismo tiempo.

## Recomendaciones

1. **No aumentar workers a ciegas.** La aplicación usa WebSocket y tareas
   programadas en memoria. Varios workers duplicarían limpiezas, recordatorios
   y asignaciones, y romperían el tiempo real entre conexiones.
2. Para escalar horizontalmente hace falta:
   - Redis pub/sub para eventos de chat y WebSocket.
   - Un solo proceso dedicado a tareas programadas o elección de líder.
   - Varios contenedores de API detrás del proxy.
3. Mientras tanto:
   - Optimizar la consulta de pedidos disponibles del repartidor.
   - Revisar el costo de crear pedidos (consultas y tareas al confirmar).
   - Añadir índices según `EXPLAIN ANALYZE`.
   - Monitorear CPU y latencia p95; alertar si el backend pasa de 80 % por varios minutos.
4. Repetir la prueba con 50 y 100 usuarios concurrentes cuando se haga el cambio
   de arquitectura, para medir el nuevo límite.

## Optimizaciones aplicadas

Después de la primera corrida se corrigieron dos problemas:

1. **Índices faltantes en `orders`:** no existían índices por cliente, negocio,
   repartidor, estado ni para pedidos disponibles. Se agregaron en la migración 108.
2. **Listado de pedidos disponibles del repartidor:** antes calculaba la ruta real
   de OSRM una por una para todos los pedidos. Ahora calcula distancia lineal para
   todos, ordena y solo pide ruta real para los 10 más cercanos, en paralelo.
   También se limita la respuesta a 100 pedidos.
3. **Creación de pedidos:** los productos del pedido se cargan en una sola consulta
   en lugar de una consulta por producto.
4. **Segunda pasada de bajo riesgo:** caché de rutas OSRM durante 45 segundos,
   caché de configuraciones durante 10 segundos, índices para listados públicos y
   menús, y menos sondeo del chat cuando el WebSocket está conectado.
5. **Pool de conexiones:** se detectó que el pool anterior (5 + 10) se agotaba
   en picos y provocaba esperas de hasta 30 segundos. Ahora es 10 + 20 con
   espera máxima de 30 segundos.

## Resultados después de optimizar

Misma prueba de 6 negocios, 30 clientes y 8 repartidores:

| Fase | Antes p95 | Después p95 | Mejora |
|---|---:|---:|---:|
| Pedidos disponibles repartidor | 2,665 ms | 185 ms | 14× |
| Lectura concurrente | 6,663 ms | 1,545 ms | 4.3× |
| Lectura concurrente p99 | 7,585 ms | 1,895 ms | 4× |
| Pedidos atendidos en 30 s | 376 | 760 | 2× |

La CPU del backend siguió alrededor del 100 % de un núcleo; la base de datos
se mantuvo por debajo del 20 % promedio.

Con la segunda pasada (caché de rutas, caché de configuración e índices adicionales),
la misma prueba de 6 negocios bajó el p95 de lectura a **941 ms** y atendió
**1,287 solicitudes en 30 segundos** (42.9 por segundo), sin errores.

Con la caché pública de listados y menús, la misma prueba atendió
**1,506 solicitudes en 30 segundos** (50.2 por segundo), con p95 de **773 ms**
y p99 de **1,098 ms**. La creación de pedidos quedó en p50 de 1.19 s y p95 de
1.88 s. No hubo errores de pool ni de aplicación.

## Corrida a escala objetivo

Datos: **60 negocios, 100 clientes, 5 repartidores y 150 pedidos**.

| Fase | Resultado |
|---|---:|
| Inicios de sesión concurrentes (107) | 107 correctos · p50 23.9 s |
| Pedidos creados | 134 de 150; los 16 rechazos fueron por coordenadas de prueba fuera de cobertura |
| Crear pedido | p50 887 ms · p95 1.31 s |
| Marcar listo | p50 382 ms · p95 701 ms |
| Pedidos disponibles repartidor | p50 60 ms · p95 152 ms |
| Aceptar pedido | 25 de 25 |
| Recoger / entregar | 32–33 ms p50 |
| Mensajes de chat | p50 168 ms · p95 444 ms |
| Leer conversación | p50 133 ms · p95 201 ms |
| Lectura concurrente (20 trabajadores, 30 s) | 979 solicitudes · p50 489 ms · p95 1.40 s · p99 1.52 s · 0 errores |

Recursos en esa corrida:

- CPU backend: promedio **102.3 %**, máximo **107.5 %** (un núcleo saturado).
- CPU PostgreSQL: promedio **22.9 %**, máximo **71.1 %**.
- Conexiones a PostgreSQL: máximo **30**.
- Sin errores de pool ni esperas de 30 segundos.

Conclusión: para **150 pedidos diarios**, 60 negocios y 5 repartidores, el sistema
responde sin errores y con margen. El único pico costoso es el inicio de sesión
masivo: 107 logins simultáneos tardan ~24 segundos por el hash de contraseña.
En uso real los logins están repartidos, no todos al mismo segundo.

## Ajustes operativos aplicados

- Pool de conexiones: **10 + 20**, espera máxima de 30 s.
- PostgreSQL: `shared_buffers=512MB`, `max_connections=200`, `work_mem=8MB`,
  `effective_cache_size=2GB`, `random_page_cost=1.1`, compresión WAL y
  `pg_stat_statements` habilitado.
- Límites de contenedor: backend **1.5 CPU / 1 GB**, PostgreSQL **0.75 CPU / 1.5 GB**.
- Healthcheck cada 5 minutos en el servidor, con rotación de log y soporte para
  webhook de alertas.
- Guía para el segundo municipio en `docs/despliegue/segundo-municipio.md`.

## Pendiente de probar

- WebSocket con muchas conexiones simultáneas.
- Pagos reales, correos, SMS, push y archivos en R2.
- App Android/iPhone en dispositivos reales.
- Recuperación ante caídas y restauración de respaldos.
