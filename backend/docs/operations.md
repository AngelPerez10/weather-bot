# Runbook paper/shadow

## Consultas verificadas el 7 de agosto de 2026

- [Documentación de APIs de Polymarket](https://docs.polymarket.com/api-reference/introduction):
  Gamma es pública y sirve el descubrimiento; CLOB publica libro y requiere autenticación
  para gestionar órdenes.
- [Eventos y mercados](https://docs.polymarket.com/market-data/fetching-markets): se consultan
  con `GET /events?active=true&closed=false` y paginación.
- [Límites oficiales](https://docs.polymarket.com/api-reference/rate-limits): Gamma limita
  `/events` a 500 peticiones por 10 s; el intervalo local por defecto es 300 s.
- [Geoblock](https://docs.polymarket.com/api-reference/geoblock): cualquier fase de orden
  debe comprobar `https://polymarket.com/api/geoblock` desde su IP de ejecución.
- [Aviation Weather Data API](https://aviationweather.gov/data/api/): el adaptador METAR
  utiliza `GET /api/data/metar` con formato JSON y un ICAO concreto. NOAA documenta un
  máximo de 100 solicitudes/minuto y recomienda consultas limitadas por estación.
- [NWS API](https://www.weather.gov/documentation/services-web-api): segundo proveedor
  oficial para estaciones estadounidenses, usado para redundancia y control de calidad.

Como muestra real se consultó el evento `highest-temperature-in-hong-kong-on-august-7-2026`.
Sus reglas indicaban el extracto diario de Hong Kong Observatory, resolución a una décima y
sin una estación identificada en los campos disponibles: el parser lo marca `NO_TRADE`.
También se observó el mercado de Shanghai que nombra la estación `ZSPD`; la admisibilidad
operativa aún depende de restricciones, accesibilidad y verificación posterior de fuente.

## Arranque local

```powershell
cd backend
Copy-Item .env.example .env
docker compose up --build
```

La API queda sólo en `127.0.0.1:8080`. Consulte `/healthz`, `/v1/markets`,
`/v1/paper/account`, `/v1/paper/orders`, `/v1/paper/positions` y `/v1/paper/trades`.
`/v1/execution/readiness` expone la validación de órdenes con forma de live, sus
latencias y bloqueos. El router es exclusivamente `dry_run`: valida idempotencia,
libro fresco, límites, desconexión y salida FOK completa a 0.99, pero no contiene
firmante ni una ruta capaz de transmitir una orden.
Para una corrida de investigación sin persistir:

```powershell
python -m weather_trader discover
```

Tras aplicar la migración inicial, añada `--persist` para guardar mercados, outcomes,
versiones de reglas y `ResolutionSpec` de forma transaccional. Si un hash de reglas cambia,
el repositorio fuerza `NO_TRADE` y conserva ambas versiones para auditoría.

## Checklist de seguridad

- [x] Sin frases semilla, claves privadas ni configuración de firma.
- [x] Contenedor sin root, filesystem API de sólo lectura y `no-new-privileges`.
- [x] El único modo activo adicional es `paper`; no existe modo `live` en el enum.
- [x] API enlazada a loopback por defecto.
- [x] Hash SHA-256 de reglas y texto original conservados.
- [x] Ambigüedad de estación, fecha, zona, unidad o redondeo produce `NO_TRADE`.
- [x] Sólo una fuente primaria allowlisted y accesible puede superar la verificación;
  la metadata del proveedor debe coincidir con el identificador de estación de las reglas.
- [x] Paper usa METAR público como evidencia secundaria y conserva el bloqueo real de fuente primaria.
- [ ] Antes de cualquier firma: revisión humana, geoblock, secret manager y servicio firmante aislado.

## Gate de Fases 8–9

`evaluate_live_readiness` genera un reporte de bloqueos. Incluso si el reporte queda sin
bloqueos, sólo habilita una revisión manual: `execution_remains_disabled` permanece
verdadero y esta versión no contiene cliente de órdenes autenticado ni firmante.

## VPS de producción de investigación

El servicio se instala como una release inmutable bajo `/opt/weather-trader/releases/` y
`/opt/weather-trader/current` apunta a la release activa. La unidad reproducible está en
`deploy/weather-trader.service`; escucha solamente en `127.0.0.1:8080`.

La configuración vive en `/etc/weather-trader.env`, con permisos `0600`. El valor remoto
de `DATABASE_URL` se adapta a `WEATHER_TRADER_DATABASE_URL` con el driver `asyncpg`; no se
copia al repositorio ni a los paquetes. Las migraciones son aditivas y se aplican antes de
cambiar el enlace `current`:

```bash
set -a
. /etc/weather-trader.env
set +a
cd /opt/weather-trader/current/backend
/opt/weather-trader/current/venv/bin/python -m alembic current
```

Comprobación operativa:

```bash
systemctl is-active weather-trader
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8080/v1/markets
journalctl -u weather-trader -n 100 --no-pager
```

Un despliegue correcto debe devolver `execution: paper`, `discovery.status: ok` y una
marca `last_success_at`. El proceso heredado que escucha en `127.0.0.1:8787` es independiente
y no forma parte de esta unidad.
