# Segundo municipio en el mismo VPS

Objetivo: un stack independiente para otro municipio, usando el mismo código,
sin compartir base de datos, archivos ni notificaciones.

## Regla principal

**Mismo repositorio, distinto despliegue.** No se copia el código ni se crea un fork.

Cada municipio tiene:

- Su propio proyecto de Docker/Coolify.
- Su propia base de datos y volumen.
- Su propio dominio.
- Su propio bucket o prefijo de R2.
- Su propia configuración de FCM.
- Sus propios respaldos.
- Su propio monitoreo.

## Recursos recomendados por stack

| Componente | CPU | RAM |
|---|---:|---:|
| Backend | 1.5 | 1 GB |
| PostgreSQL | 0.75 | 1.5 GB |
| OSRM (compartido si aplica) | 1.0 | 1–2 GB |

Con dos stacks, el VPS de 4 vCPU y 15 GB alcanza, pero conviene monitorear
la CPU. Si ambos tienen picos simultáneos, considerar 6 u 8 vCPU.

## Variables de entorno del nuevo stack

Además de las actuales:

```env
APP_NAME=TuPedidoJR Michoacán
APP_URL=https://tupedidojr-michoacan.mx
DATABASE_URL=postgresql+asyncpg://usuario:password@db:5432/municipio2
DATABASE_URL_SYNC=postgresql+psycopg2://usuario:password@db:5432/municipio2
POSTGRES_USER=usuario
POSTGRES_PASSWORD=password
POSTGRES_DB=municipio2
SECRET_KEY=...
NOINDEX=true
```

Cambiar también:

- Credenciales de Mercado Pago.
- Configuración de correo.
- WhatsApp/SMS.
- R2: bucket o prefijo distinto.
- FCM: proyecto o configuración distinta.
- Dominio y certificado.

## Compose de referencia

No copies literales las etiquetas de Traefik del stack actual. En Coolify,
crea un proyecto nuevo y deja que genere el proxy para el dominio nuevo.

La estructura debe ser:

```yaml
services:
  db:
    image: postgis/postgis:16-3.4
    restart: unless-stopped
    environment:
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: ${POSTGRES_DB}
    volumes:
      - pgdata:/var/lib/postgresql/data
    cpus: 0.75
    mem_limit: 1536m
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER} -d ${POSTGRES_DB}"]
      interval: 10s
      timeout: 5s
      retries: 10

  backend:
    build:
      context: https://github.com/Lodoman-old/TuPedidoJR.git#main:backend
    restart: unless-stopped
    depends_on:
      db:
        condition: service_healthy
    env_file:
      - .env
    volumes:
      - uploads:/app/static/uploads
      - tiles:/app/static/tiles
      - downloads:/app/static/downloads
    cpus: 1.5
    mem_limit: 1024m
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
      interval: 30s
      timeout: 5s
      retries: 5

volumes:
  pgdata:
  uploads:
  tiles:
  downloads:
```

El compose real de Coolify incluirá las etiquetas de Traefik y el nombre del
proyecto. No compartas el mismo volumen ni la misma red interna.

## PostgreSQL del nuevo stack

Aplicar los mismos ajustes que el stack actual:

```sql
ALTER SYSTEM SET shared_buffers='512MB';
ALTER SYSTEM SET max_connections=200;
ALTER SYSTEM SET work_mem='8MB';
ALTER SYSTEM SET maintenance_work_mem='128MB';
ALTER SYSTEM SET effective_cache_size='2GB';
ALTER SYSTEM SET random_page_cost=1.1;
ALTER SYSTEM SET checkpoint_completion_target=0.9;
ALTER SYSTEM SET wal_compression=on;
ALTER SYSTEM SET shared_preload_libraries='pg_stat_statements';
ALTER SYSTEM SET pg_stat_statements.max=5000;
ALTER SYSTEM SET pg_stat_statements.track='all';
```

Después:

```sql
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
```

Reiniciar el contenedor de base de datos y luego el backend.

## OSRM

- Si el mapa cubre ambos municipios, **comparte un solo OSRM**.
- Si Michoacán necesita otro extracto, crea un OSRM separado con límite de
  memoria y CPU.
- Configura `OSRM_URL` en cada stack según corresponda.

## Respaldos

- `pg_dump` diario por stack.
- Horarios distintos: 2:00 AM y 3:00 AM.
- Guardar fuera del VPS.
- Probar restauración.
- No respaldar solo dentro del mismo volumen.

## Monitoreo

- Healthcheck cada 5 minutos por dominio.
- Monitor externo (UptimeRobot o similar) para cada dominio.
- Alertas de CPU, disco y errores 500.
- Revisar `pg_stat_statements` después de la primera semana.

## Checklist de salida

- [ ] Dominio y DNS apuntando al VPS.
- [ ] Certificado SSL emitido.
- [ ] Base de datos nueva y migraciones al día.
- [ ] Afiliación y configuración inicial cargadas.
- [ ] R2 propio verificado.
- [ ] FCM propio verificado.
- [ ] Correo y WhatsApp verificados.
- [ ] Respaldos programados y probados.
- [ ] Monitoreo externo activo.
- [ ] Límites de CPU y memoria aplicados.
- [ ] Prueba de pedido completo: negocio, cliente y repartidor.
- [ ] Prueba de chat, audio, ubicación y push.
- [ ] Prueba de carga con ambos stacks al mismo tiempo.
- [ ] Documento de contactos y responsables del municipio.
