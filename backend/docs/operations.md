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

## Diagnóstico remoto (cómo la IA ve el bot en vivo en el VPS)

Todo lo de abajo es de solo lectura y no requiere el archivo `.env` — respeta la regla de
secretos de `AGENTS.md`. Es el procedimiento usado el 2026-09-04 para diagnosticar por qué
el bot llevaba horas sin cerrar operaciones.

**1. Túnel a la API** (para health/`/v1/*` desde la máquina local, sin exponer el puerto):

```powershell
ssh -i "$env:USERPROFILE\.ssh\claude_weathertrader" -N -L 8080:127.0.0.1:8080 root@185.99.255.238
```

Con el túnel abierto: `curl http://127.0.0.1:8080/healthz` da el resumen completo del ciclo
(`discovery.paper_last_cycle_at`, `paper_closed_trade_count`, `paper_entry_orders_open`,
`paper_entry_order_expiry_reasons`, etc.). Es el primer lugar para confirmar que el proceso
sigue vivo y cuándo corrió su último ciclo — pero **no** explica por qué una orden concreta no
llena; para eso hace falta lo siguiente.

**2. Comandos directos por SSH** (sin túnel, una sola conexión):

```bash
# Deploy y servicio: ¿el código corriendo es el que se cree que es?
ssh -i ~/.ssh/claude_weathertrader root@185.99.255.238 "cd /opt/weather-trader/current/backend && stat -c '%y %n' src/weather_trader/paper/engine.py; systemctl show weather-trader -p ActiveState,SubState,ExecMainStartTimestamp"

# Logs: fills reales y errores/tracebacks (no ruido de reconexiones normales)
ssh -i ~/.ssh/claude_weathertrader root@185.99.255.238 "journalctl -u weather-trader --since '6 hours ago' --no-pager | grep -iE 'fill|error|exception|traceback'"

# Estado real: cada orden abierta con su precio límite (más fiable que /healthz para
# depurar una orden concreta, porque /healthz sólo agrega contadores)
ssh -i ~/.ssh/claude_weathertrader root@185.99.255.238 "python3 -c \"
import json
d = json.load(open('/var/lib/weather-trader/paper-state.json'))
for o in d.get('orders', []):
    if o.get('status') == 'OPEN':
        print(o.get('limit_price'), o.get('token_id'), o.get('title')[:50])
\""
```

**3. Comparar contra el libro real de Polymarket** (público, sin autenticación, útil para
confirmar si una orden que no llena es un problema de precio o de que simplemente no hay
vendedor):

```bash
curl -s "https://clob.polymarket.com/book?token_id=<token_id>" | python3 -c "
import json,sys
d = json.load(sys.stdin)
print('mejor bid ajeno:', d.get('bids',[])[-1] if d.get('bids') else None)
print('mejor ask:', d.get('asks',[])[0] if d.get('asks') else None)
"
```

Esto fue justo lo que reveló el problema del 2026-09-04: 12/12 órdenes selladas abiertas
tenían `limit_price` clavado en el techo estático `paper_max_entry_price` (0.985), mientras
sus libros ya tenían otros bids ajenos en 0.99–0.999 y ningún ask — nuestra orden nunca
llegaba al frente de la fila. El deploy y el servicio estaban sanos; el problema era de
precio, no de infraestructura.

**4. Gamma API pública** (metadata/imagen/slug de un mercado por su `market_id`, el mismo
`id` numérico de Gamma — usado también por el panel en `frontend/src/lib/gamma.ts`):

```bash
curl -s "https://gamma-api.polymarket.com/markets/<market_id>"
```

Usa la ruta de recurso único (`/markets/{id}`), no el filtro de lista (`/markets?id=`) — este
último descarta silenciosamente algunos mercados ya cerrados/liquidados.
