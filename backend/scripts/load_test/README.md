# Simulación de carga

Estos scripts crean datos de prueba, ejecutan una simulación y los eliminan.

> Nunca los ejecutes contra una base con datos reales sin revisar antes el prefijo
> `carga.<RUN_ID>.` y el nombre `PRUEBA CARGA <RUN_ID>`.

## 1. Crear datos de prueba

```bash
docker cp backend/scripts/load_test/seed_load.py backend:/tmp/seed_load.py
docker exec -e PYTHONPATH=/app backend python /tmp/seed_load.py
docker cp backend:/tmp/carga_seed.json /tmp/carga_seed.json
```

Crea:

- 1 dueño con 6 negocios activos.
- 30 clientes.
- 8 repartidores disponibles.
- 1 administrador.
- 3 productos por negocio.

La contraseña de todos los usuarios de prueba es `Carga1234`.

### Escala objetivo

Para simular 60 negocios, 100 clientes y 5 repartidores:

```bash
docker exec -e PYTHONPATH=/app \
  -e LOAD_BUSINESSES=60 -e LOAD_CUSTOMERS=100 -e LOAD_COURIERS=5 \
  backend python /tmp/seed_load.py
```

Y para lanzar 150 pedidos con esa base:

```bash
docker run --rm \
  --network container:backend \
  -e LOAD_ORDERS=150 -e LOAD_READY_ORDERS=150 \
  -e LOAD_ACCEPTS=25 -e LOAD_PICKUPS=15 -e LOAD_DELIVERS=8 \
  -e LOAD_CHAT_ORDERS=50 -e LOAD_READ_WORKERS=20 \
  -v /tmp/load_test.py:/load_test.py:ro \
  -v /tmp/carga_seed.json:/carga_seed.json:ro \
  --entrypoint python <imagen-backend> /load_test.py
```

## 2. Ejecutar la simulación

```bash
docker run --rm \
  --network container:backend \
  -v /tmp/load_test.py:/load_test.py:ro \
  -v /tmp/carga_seed.json:/carga_seed.json:ro \
  --entrypoint python <imagen-backend> /load_test.py
```

Variables opcionales:

- `LOAD_BASE_URL` (por defecto `http://127.0.0.1:8000`).
- `LOAD_SEED_PATH` (por defecto `/carga_seed.json`).
- `LOAD_READ_SECONDS` (por defecto `30`).

La simulación:

1. Inicia sesión con todos los usuarios.
2. Crea 120 pedidos en efectivo.
3. Marca 80 pedidos como listos.
4. Repartidores aceptan 40, recogen 20 y entregan 10.
5. Envía 156 mensajes de chat y lee 40 conversaciones.
6. Hace 30 segundos de lectura concurrente (20 trabajadores).

## 3. Limpiar datos

```bash
docker cp backend/scripts/load_test/cleanup_load.py backend:/tmp/cleanup_load.py
docker cp /tmp/carga_seed.json backend:/tmp/carga_seed.json
docker exec -e PYTHONPATH=/app backend python /tmp/cleanup_load.py
```

Borra pedidos, chats, repartidores, negocios y usuarios creados por la corrida.
