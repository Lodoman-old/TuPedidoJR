# Operación y monitoreo

## Healthcheck en el servidor

Copia el script y hazlo ejecutable:

```bash
sudo install -m 755 backend/scripts/ops/healthcheck.sh /usr/local/bin/tupedidojr-healthcheck.sh
sudo touch /var/log/tupedidojr-health.log
sudo chmod 640 /var/log/tupedidojr-health.log
```

Cron cada 5 minutos:

```bash
sudo tee /etc/cron.d/tupedidojr-health >/dev/null <<'EOF'
*/5 * * * * root /usr/local/bin/tupedidojr-healthcheck.sh
EOF
sudo chmod 644 /etc/cron.d/tupedidojr-health
```

Rotación del log:

```bash
sudo tee /etc/logrotate.d/tupedidojr-health >/dev/null <<'EOF'
/var/log/tupedidojr-health.log {
    weekly
    rotate 8
    compress
    missingok
    notifempty
    copytruncate
}
EOF
```

Prueba manual:

```bash
sudo /usr/local/bin/tupedidojr-healthcheck.sh
sudo cat /var/log/tupedidojr-health.log
```

### Alertas por webhook

El script puede enviar una alerta si defines `ALERT_WEBHOOK_URL`:

```bash
export ALERT_WEBHOOK_URL="https://hooks.slack.com/services/..."
```

El payload incluye `text` y `content`, así que funciona con Slack, Google Chat
o Discord. Si no defines webhook, la alerta queda en el log y en `syslog`.

## Monitoreo externo

Además del script, configura un monitor gratuito fuera del VPS
(UptimeRobot, Better Stack o similar) apuntando a:

- `https://tupedidojr.com/health`
- Intervalo: 5 minutos
- Alerta: correo o Telegram

Eso detecta caídas del servidor o de la red aunque el propio VPS esté caído.

## Respaldos

- Programar `pg_dump` diario fuera del VPS.
- Conservar al menos 7 días.
- Probar una restauración cada mes.
- No guardar los respaldos únicamente en el mismo disco.

## Límites actuales

- Backend: 1.5 CPU y 1 GB de RAM.
- PostgreSQL: 0.75 CPU y 1.5 GB de RAM.
- Los límites aplicados con `docker update` se pierden si el contenedor se
  recrea. Repítelos o inclúyelos en el compose de Coolify.
