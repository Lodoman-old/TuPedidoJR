#!/usr/bin/env bash
# Revisión básica de salud para TuPedidoJR.
# Instalación recomendada: /usr/local/bin/tupedidojr-healthcheck.sh
# Cron: */5 * * * * root /usr/local/bin/tupedidojr-healthcheck.sh

set -u

HEALTH_URL="${HEALTH_URL:-https://tupedidojr.com/health}"
BACKEND_CONTAINER="${BACKEND_CONTAINER:-backend-kkmc2prxbhshsqfnwhchd2qf}"
DB_CONTAINER="${DB_CONTAINER:-db-kkmc2prxbhshsqfnwhchd2qf}"
LOG_FILE="${LOG_FILE:-/var/log/tupedidojr-health.log}"
DISK_LIMIT="${DISK_LIMIT:-85}"
ALERT_WEBHOOK_URL="${ALERT_WEBHOOK_URL:-}"

timestamp="$(date -Is)"
code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "$HEALTH_URL" 2>/dev/null || echo 000)"
backend="$(docker inspect -f '{{.State.Health.Status}}' "$BACKEND_CONTAINER" 2>/dev/null || echo unknown)"
db="$(docker inspect -f '{{.State.Health.Status}}' "$DB_CONTAINER" 2>/dev/null || echo unknown)"
disk="$(df -P / | awk 'NR==2 {gsub("%", "", $5); print $5}')"

failed=0
reasons=""
if [ "$code" != "200" ]; then
  failed=1
  reasons="${reasons} health=${code}"
fi
if [ "$backend" != "healthy" ]; then
  failed=1
  reasons="${reasons} backend=${backend}"
fi
if [ "$db" != "healthy" ]; then
  failed=1
  reasons="${reasons} db=${db}"
fi
if [ "${disk:-0}" -ge "$DISK_LIMIT" ]; then
  failed=1
  reasons="${reasons} disco=${disk}%"
fi

line="${timestamp} health=${code} backend=${backend} db=${db} disco=${disk}%"
echo "$line" >> "$LOG_FILE"

if [ "$failed" -ne 0 ]; then
  message="ALERTA TuPedidoJR:${reasons}"
  logger -t tupedidojr "$message"
  if [ -n "$ALERT_WEBHOOK_URL" ]; then
    payload="$(printf '{"text":"%s","content":"%s"}' "$message" "$message")"
    curl -sS -o /dev/null --max-time 10 \
      -H 'Content-Type: application/json' \
      -d "$payload" \
      "$ALERT_WEBHOOK_URL" || true
  fi
  exit 1
fi

exit 0
