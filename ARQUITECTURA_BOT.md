# Especificación técnica del Weather Bot

Este documento proporciona a otra IA (o a un operador humano) el contexto técnico y operativo completo del proyecto. Última revisión arquitectónica: **2026-08-31**.

## 1. Resumen ejecutivo

Weather Bot es un sistema asíncrono de investigación y trading simulado para mercados diarios de temperatura de Polymarket.

Su objetivo operativo del usuario es **cero pérdidas**: cada entrada debe estar respaldada por certeza física (extremo diario ya registrado e irreversible), no por una probabilidad de pronóstico. El bot compra cuando existe oportunidad válida y publica inmediatamente una salida completa a `0.99`.

El bot intenta capturar principalmente:

1. **First mover meteorológico.** Una observación oficial nueva hace que un outcome sea irreversible antes de que el libro de Polymarket termine de reaccionar.
2. **Movimiento rápido de mercado.** El extremo del día ya está sellado y el libro muestra señales de que el precio podría alcanzar `0.99` rápidamente: compras reales a 99¢, reducción de cola, cambios de otros grados del mismo evento y comportamiento histórico similar.

Actualmente funciona exclusivamente en **`paper/shadow`**. Simula órdenes con reglas realistas de profundidad, cola, comisiones y frescura del libro, pero no transmite órdenes reales ni mueve dinero. `shadow-live` valida cada fill paper contra la política de ejecución real sin enviarla al CLOB.

El wallet de referencia:

```text
0x6011655c4afb76f36dd1b08a137a1ba73466b31e
```

se utiliza exclusivamente para estudiar patrones generales de precios, horarios y duración. Sus operaciones **nunca** son una señal de entrada y no existe copytrading.

### Estado operativo (2026-09-06)

- Las métricas paper se reiniciaron a cero el 2026-08-31 ~21:56 UTC con todos los arreglos de pérdida activos. El estado previo está archivado en `/var/lib/weather-trader/reset-archive-20260831T215548Z/` del VPS.
- Resultados de la corrida limpia: **18 cerradas, 16 ganadas**. Las dos pérdidas fueron causadas por defectos propios, ya corregidos (Londres −$0.03 por una venta armada bajo coste; Beijing −$0.79 por la banda de drawdown de 12 puntos). Ninguna pérdida por clima hasta la fecha.
- `paper_require_monotonic_confirmation=true` para los carriles clásicos: toda entrada exige extremo diario irreversible. El carril **probabilístico** (`paper_probabilistic_entry_*`, umbrales propios 0.80 / 0.05) es la excepción deliberada y está activo desde 2026-09-04.
- Gates de corroboración simétricos (20 s cada uno) para lecturas de fuente única.
- Stop-loss por precio a 50¢ tras 45 s, con bypass si la estación sigue confirmando monotónicamente la entrada.
- **Salida por clima para posiciones de pronóstico (2026-09-06):** `forecast_invalidated_exit` cierra en cuanto la lectura de la estación hace imposible el resultado. La banda de drawdown por precio (`paper_probabilistic_entry_max_drawdown`) quedó en **0/apagada**; el único respaldo por precio es el piso profundo de 50¢.
- Filtro `hourly_data_only` para mercados que resuelven con la tabla horaria oficial (no lecturas de 5 minutos).

## 2. Vista general de arquitectura

### 2.1 Diagrama principal

```mermaid
flowchart TB
    subgraph Polymarket["Polymarket"]
        Gamma[Gamma API]
        ClobREST[CLOB REST]
        ClobWS[CLOB WebSocket]
    end

    subgraph Discovery["Descubrimiento"]
        DiscSvc[MarketDiscoveryService]
        RulesParser[ResolutionRulesParser]
        Gamma --> DiscSvc
        DiscSvc --> RulesParser
    end

    subgraph Weather["Capa meteorológica"]
        direction TB
        subgraph Contractual["Fuentes contractuales"]
            WU[Weather Underground Daily]
            NWS[api.weather.gov NWS]
            IntlTS[weather.gov/wrh/timeseries<br/>Synoptic vía WeatherGovTimeseries]
        end
        subgraph Fast["Fast lane velocidad"]
            TGFTP[tgftp METAR]
            AWC[NOAA Aviation Weather]
            CheckWX[CheckWX METAR]
        end
        subgraph Corroboration["Corroboración independiente"]
            TWC[The Weather Company]
            Synoptic[Synoptic Data]
            CheckWXCorr[CheckWX corroboración global]
        end
        Ensemble[Open-Meteo Ensemble<br/>solo asesor]
    end

    subgraph Runtime["DiscoveryRuntime — runtime.py"]
        ReadModel[ReadModel en memoria]
        Books[LocalOrderBook por token]
        ClobWS --> Books
        ClobREST --> Books
        DiscSvc --> ReadModel
        Weather --> Extrema[Caches de extremos por estación/fecha]
        Extrema --> Candidates[Candidatos PaperCandidate]
        Books --> Candidates
        ReadModel --> Candidates
        Ensemble -.->|hot promotion + sanity veto| Candidates
    end

    subgraph Execution["Motor paper"]
        Engine[PaperTradingEngine]
        Gates[Gates: monotónica, corroboración,<br/>edge, libro, stop-loss]
        Candidates --> Engine
        Engine --> Gates
        Gates --> Paper[Órdenes / posiciones simuladas]
        Shadow[DryRunExecutionRouter<br/>shadow-live]
        Paper --> Shadow
    end

    subgraph Outputs["Salidas"]
        Checkpoint[Checkpoint JSON local]
        Postgres[(PostgreSQL auditoría)]
        Telegram[Telegram]
        API[FastAPI :8080]
        Frontend[React Dashboard]
        Paper --> Checkpoint
        Paper --> Postgres
        Paper --> Telegram
        Paper --> API
        API --> Frontend
    end

    Books -->|reactor WS 50ms| Engine
```

### 2.2 Jerarquía de fuentes contractuales

```mermaid
flowchart TD
    Rules[Reglas del mercado] --> Source{Fuente de resolución}
    Source -->|Wunderground| WU[WU Daily Observations]
    Source -->|weather.gov timeseries| Geo{Estación US K?}
    Geo -->|Sí| NWS[api.weather.gov]
    Geo -->|No| Intl[WeatherGovTimeseriesProvider]
    WU --> Hourly{hourly_data_only?}
    NWS --> Hourly
    Intl --> Hourly
    Hourly -->|Sí, sin fila horaria| Fail[None — fail-closed]
    Hourly -->|Sí, con fila horaria| OK[Extrema contractual]
    Hourly -->|No| OK
    Hourly -->|No, sin contractual| METAR[METAR AWC último recurso]
```

El componente central que coordina todo es `backend/src/weather_trader/runtime.py` (`DiscoveryRuntime`). No contiene toda la lógica de trading; conecta proveedores, cachés, libros, motor paper, persistencia, Telegram y API.

## 3. Runtime: loops y tareas asíncronas

`DiscoveryRuntime` arranca múltiples tareas concurrentes al iniciar (`api/app.py` → `lifespan`):

| Tarea | Intervalo (prod) | Función |
|---|---|---|
| `_run` | ~300 s | Discovery Gamma, parseo de reglas, upsert PostgreSQL, reconfiguración de shards WebSocket |
| `_run_paper_data` | ~1 s (loop) | Refresco base: AWC (~30 s), fast lane, fuentes primarias, ensemble |
| `_run_hot_weather` | ~3 s | Estaciones hot (promovidas por libro + forecast-hot) |
| `_run_twc_weather` | ~10 s | TWC como corroboración |
| `_run_synoptic_weather` | ~60 s | Synoptic US como corroboración |
| `_run_checkwx_corroboration` | ~15 s | CheckWX global como segunda fuente independiente |
| `_run_nws_weather` | ~60 s | Extrema contractuales US vía api.weather.gov |
| `_run_intl_timeseries` | ~120 s | Extrema contractuales internacionales |
| `_run_paper` | ~3 s | Ciclo REST completo: construye candidatos → `engine.cycle()` |
| `_run_paper_market_reactor` | Event-driven | Reacción a updates WebSocket coalescidos (50 ms) → `engine.market_update()` |
| `_run_paper_resolutions` | ~60 s | Reconciliación de mercados cerrados vía Gamma |
| `_run_paper_persistence` | Cola async | Checkpoint JSON + PostgreSQL (no bloquea hot path) |

**Dual-path de evaluación:** el ciclo REST (~3 s) cubre todo el universo; el market reactor reacciona en sub-segundo a cambios de libro vía WebSocket. Los movimientos accionables del libro promueven temporalmente sus estaciones meteorológicas (`paper_actionable_station_promotion_seconds=180`).

## 4. Tecnologías utilizadas

### Backend

- Python 3.12, FastAPI, Uvicorn, `asyncio`
- Pydantic 2, Pydantic Settings
- HTTPX asíncrono, WebSockets
- SQLAlchemy 2 asíncrono, asyncpg, PostgreSQL, Alembic
- Prometheus Client, `py-clob-client-v2`
- ZoneInfo, `tzdata`, Pytest, Ruff, MyPy estricto

Definición en `backend/pyproject.toml`. Redis aparece como dependencia y variable de configuración, pero **no** es dependencia crítica del flujo operativo.

### Frontend

- React 19, TypeScript 5.8, Vite 6, Tailwind CSS 4, Lucide React, pnpm

Definición en `frontend/package.json`.

### Infraestructura

- Ubuntu 24.04, VPS (`185.99.255.238`)
- systemd (`weather-trader.service`), venv Python
- Release activa en `/opt/weather-trader/releases/<timestamp>` con symlink `current`
- PostgreSQL como auditoría asíncrona
- Checkpoint JSON en `/var/lib/weather-trader/paper-state.json`
- API enlazada a `127.0.0.1:8080` (acceso vía túnel SSH)
- Despliegue: `backend/deploy/deploy-shadow-live.ps1`
- Config producción: `backend/deploy/weather-trader-checkpoint.conf`
- Diagnóstico en vivo (cómo la IA inspecciona el bot corriendo: túnel + `/healthz`, logs por
  SSH, órdenes reales en `paper-state.json`, libro público de Polymarket): ver
  `backend/docs/operations.md` → "Diagnóstico remoto"

## 5. Estructura principal del backend

### `api/`

Expone la API HTTP del panel y monitoreo. Archivo principal: `backend/src/weather_trader/api/app.py`.

Endpoints:

```text
GET /healthz
GET /metrics
GET /v1/markets
GET /v1/markets/{market_id}/resolution-spec
GET /v1/shadow-proposals
GET /v1/execution/readiness
GET /v1/paper/account
GET /v1/paper/positions
GET /v1/paper/orders
GET /v1/paper/trades
GET /v1/paper/signals
```

La API **no** consulta PostgreSQL en cada petición. Lee un `ReadModel` en memoria actualizado por el runtime.

### `discovery/`

- `gamma.py` — cliente REST Gamma
- `service.py` — filtra eventos de temperatura, asocia token IDs, detecta cambios de reglas

Responsabilidades: paginar eventos activos, filtrar máxima/mínima, extraer tokens Yes/No, registrar liquidez, descargar mercados cerrados para liquidación, invalidar si cambian reglas (~300 s).

### `resolution_rules/`

- `parser.py` — convierte reglas textuales en `ResolutionSpec` determinista

Extrae: ciudad, fecha local, zona horaria, estación ICAO, fuente de resolución, unidad, redondeo, ventana de observación, **`hourly_data_only`**, ambigüedades. Calcula hash SHA-256; si cambia, el mercado queda invalidado. Falla cerrado si falta estación, fecha, zona, unidad o redondeo.

### `weather/`

Proveedores meteorológicos (ver sección 9).

### `market_data/`

- `websocket.py` — WebSocket CLOB multi-shard
- `order_book.py` — `LocalOrderBook` con snapshot+delta
- `rest.py` — reconciliación REST
- `contracts.py` — tipos de libro

### `paper/`

- `engine.py` — motor de trading simulado (entradas, salidas, stop-loss, analytics)
- `models.py` — `PaperSignal`, `PaperOrder`, `PaperPosition`, `PaperClosedTrade`, `PaperAccount`
- `analytics.py` — calibración y modelo pasivo de salida a 99¢
- `checkpoint.py` — persistencia atómica JSON
- `audit.py` — compactación de señales

### `execution/`

- `paper.py` — simulador de fills taker
- `dry_run.py` — `DryRunExecutionRouter` (shadow-live)
- `shadow.py` — propuestas shadow deterministas
- `live.py` — router CLOB autenticado (**deshabilitado** en producción)
- `guard.py` — stub legacy

### `signals/`

- `gate.py` — gate genérico fail-closed
- `temperature_market.py` — parseo de rangos y lógica monotónica
- `intraday_model.py`, `empirical_model.py`, `outcomes.py` — soporte backtesting

### `database/`

SQLAlchemy async + repositorios. PostgreSQL es auditoría append-only; no bloquea el ciclo.

### `notifications/`

- `telegram.py` — cola async, comandos de solo lectura

### `monitoring/`

- `readiness.py` — blockers shadow-live y live

## 6. Interpretación de los contratos

Cada pregunta se convierte en un intervalo matemático. Parser en `signals/temperature_market.py`.

Ejemplos:

```text
Will the highest temperature be 30°C?          → exactamente 30°C
Will the highest temperature be between 90-91°F? → intervalo 90–91°F
Will the highest temperature be 29°C or below?   → ≤ 29°C
Will the highest temperature be 35°C or higher?  → ≥ 35°C
```

El bot diferencia: máxima/mínima, Celsius/Fahrenheit, exacto/intervalo/límite inferior/límite superior. Cálculos internos con `Decimal`, nunca `float`.

## 7. Fecha local de cada mercado

El bot **no** considera "hoy" exclusivamente desde Ciudad de México (`paper_current_date_only=true` en prod evalúa la fecha en la zona horaria de cada ciudad).

Para cada mercado: obtiene ciudad → zona horaria → convierte UTC a hora local → compara con la fecha del contrato. No opera mercados pasados ni de mañana respecto a la ciudad correspondiente.

## 8. Datos del libro de Polymarket

### WebSocket público

Archivos: `market_data/websocket.py`, `market_data/order_book.py`.

Configuración de producción:

```text
Hasta 400 tokens por conexión
Hasta 8 conexiones WebSocket
Coalesce de eventos: 50 ms
Universo accionable: ~2,000+ tokens
```

Cada token mantiene un `LocalOrderBook` con: mejores compradores/vendedores, profundidad por precio, hash, timestamps (exchange, recepción, validación), estado sincronizado/desincronizado.

### REST

Carga libro inicial, repara desincronizados, reconcilia periódicamente (~30 s). No depende exclusivamente de deltas incrementales.

### Dual-path de evaluación

- **Market reactor:** reacción a cambios WebSocket (sub-segundo con coalesce 50 ms)
- **Ciclo REST:** revisión completa cada ~3 s

El WebSocket despierta evaluación sin esperar al ciclo completo. Los cambios accionables del libro promueven estaciones meteorológicas para refresco observacional prioritario.

## 9. Fuentes meteorológicas

### 9.1 Roles por fuente

| Provider | `name` interno | Rol | Archivo |
|---|---|---|---|
| **WeatherUndergroundDailyProvider** | `wunderground_daily_observations` | **Contractual** (tabla Daily Observations) | `wunderground.py` |
| **NationalWeatherServiceProvider** | `noaa_nws` | **Contractual** US K-stations (~5 min) | `nws.py` |
| **WeatherGovTimeseriesProvider** | `weather_gov_wrh_timeseries` | **Contractual internacional** (Synoptic con token público weather.gov) | `weather_gov_timeseries.py` |
| **AviationWeatherProvider** | `noaa_aviation_weather` | Secundario/rápido, historial METAR | `aviation_weather.py` |
| **TgftpObservationProvider** | `nws_tgftp_metar` | **Fast lane** (más baja latencia METAR, sin costo) | `tgftp.py` |
| **CheckWxObservationProvider** | `checkwx_metar` | Fast lane fallback **o** corroboración global | `checkwx.py` |
| **SynopticObservationProvider** | `synoptic_data` | Corroboración US independiente | `synoptic.py` |
| **WeatherCompanyObservationProvider** | `twc_currents_on_demand` | Comparación/corroboración (no contractual) | `weather_company.py` |
| **OpenMeteoEnsembleProvider** | (ensemble) | **Asesor únicamente** — nunca autoriza entradas | `ensemble.py` |

### 9.2 Jerarquía contractual (`_contractual_extrema` en runtime)

1. Reglas apuntan a **Wunderground** → `_primary_extrema_cache`
2. Reglas apuntan a **weather.gov/wrh/timeseries**:
   - Estación US K → `_nws_extrema_cache` (api.weather.gov)
   - Internacional → `_intl_timeseries_extrema_cache`
   - Si `hourly_data_only=True` y no hay extrema filtrada → **`None` (fail-closed)**
   - Último recurso (solo si no hourly-only): METAR AWC del mismo día

### 9.3 Fast lane (velocidad, no autoridad)

- **tgftp** (`tgftp_enabled=true`): servidor raw-text NWS, ~21–87 s adelante de aviationweather.gov, 48 estaciones, refresh ~15 s
- **NOAA Aviation Weather**: universo completo, refresh base ~30 s
- **CheckWX**: acelerador METAR con presupuesto diario (prod: 250,000 req/día → ~15 s entre lotes de 25 estaciones)

Hot lane: hasta 8 estaciones prioritarias cada ~3 s (promovidas por actividad del libro o forecast-hot).

### 9.4 Corroboración independiente

Fuentes que **nunca** sustituyen silenciosamente la fuente contractual, pero alimentan los gates de dos fuentes:

- **CheckWX corroboración** (`checkwx_corroboration_enabled`): segunda lectura METAR global independiente
- **Synoptic**: feed US independiente (lento, ~60 s)
- **TWC**: comparación rápida (~10 s en estaciones prioritarias)

### 9.5 Weather Underground (contractual)

Cuando las reglas indican WU como fuente de resolución, su tabla Daily Observations es la autoridad. Refresh completo ~300 s; estaciones promovidas ~10 s. `paper_require_primary_source_confirmation=true` exige tabla contractual fresca o first-mover secundario.

### 9.6 api.weather.gov / NWS (contractual US)

Publica ~cada 5 minutos (más frecuente que METAR horario). Caché propia `_nws_extrema_cache` separada del caché METAR general para evitar colisiones de clave `(station, observed_at)`.

### 9.7 WeatherGovTimeseries (contractual internacional)

Mercados no-US que nombran `www.weather.gov/wrh/timeseries?site=<ICAO>` como fuente. La página es un visor JS sobre el endpoint `stations/timeseries` de Synoptic con token público de weather.gov. El provider envía cabecera `Origin: https://www.weather.gov` y ventana `recent=` (no rango start/end). No requiere cuenta Synoptic propia. Verificado en producción: 35+ estaciones internacionales con extrema contractual.

### 9.8 Open-Meteo Professional Ensemble

Modelos: ICON Seamless, GFS 0.25, ECMWF IFS 0.25, Google WeatherNext 2 Ensemble.

Configuración: lotes de 5 ubicaciones, 4 concurrentes, refresh ~10 min, presupuesto 140,000 llamadas ponderadas/día, mínimo 100 miembros, 3 modelos, corrección de sesgo máx 2.5°C.

**Rol estrictamente asesor** (con `paper_require_monotonic_confirmation=true`):

1. **Hot promotion** (`paper_forecast_hot_promotion_*`): promueve hasta 3 estaciones al carril de observación de 3 s cuando el ensemble ya da el outcome casi seguro y el libro aún no lo valora. Puramente latencia; no autoriza entradas.
2. **Sanity veto** (`paper_forecast_sanity_veto_*`): retiene lecturas de fuente única sin corroborar cuyo outcome el ensemble pone por debajo del 15%. Estrictamente sustractivo: solo puede bloquear, nunca permitir.

## 10. Granularidad de resolución (`hourly_data_only`)

Muchos mercados dicen: *"This market will resolve off of the Hourly Data provided using the Show Hourly Data button"*.

Una estación ASOS moderna publica lecturas cada 5 minutos; esas filas intermedias pueden salirse un grado entero del reporte horario oficial. Caso real: Austin 2026-08-31 marcó 100°F en el flujo de 5 minutos mientras la vista horaria nunca pasó de 99°F.

`ResolutionSpec.hourly_data_only` se parsea de las reglas. Cada `Observation` lleva `hourly_report`:

- **NWS**: filas con `rawMessage` (METAR/SPECI programado)
- **Intl timeseries**: filas con `sea_level_pressure` (solo METAR/SPECI oficial lo reporta)
- **Otras redes**: minutos alrededor de la hora en punto

Si un mercado horario no tiene lectura contractual filtrada, `_contractual_extrema` devuelve `None` y **no se entra**. Nunca caer al caché METAR sin filtrar para esos mercados.

## 11. Ingesta y deduplicación meteorológica

Cada observación contiene: `station_id`, `observed_at`, `received_at`, `provider_received_at`, temperatura original y en Celsius, `source`, `raw_report`, `quality_flags`, `corrected`, `hourly_report`.

El sistema diferencia: momento real de observación, recepción del proveedor, recepción local. Evita look-ahead y mide latencia real.

Deduplicación por `station_id + observed_at`. Si NOAA y CheckWX entregan el mismo METAR, la segunda copia no reinicia el reloj de first mover.

Por estación y fecha local se mantienen: máxima/mínima observada, última lectura, fuente, retrasos de proveedor y detección.

**Frescura por `observed_at`**, no por re-descarga: un METAR viejo re-descargado no parece nuevo.

## 12. Cálculo de probabilidades

### Evidencia monotónica (autoriza entradas)

Una máxima diaria nunca puede disminuir; una mínima nunca puede aumentar. Si la estación ya reportó un valor que hace imposible el outcome `Yes`, el `No` puede tratarse como irreversible (sujeto a fuente, reglas, libro y riesgo).

### Evidencia de ensemble (carril cerrado para entradas)

Con `paper_require_monotonic_confirmation=true`, el ensemble **no autoriza entradas**. Sigue informando hot promotion y sanity veto. Sin esta restricción, el ensemble contaría miembros dentro del rango y calcularía P(Yes)/P(No) con ajustes de sesgo, redondeo y calibración.

## 13. Significado de confianza `0.997`

Una confianza de `0.997` significa que el modelo estima ~99.7% de probabilidad para el outcome comprado. **No** significa: apuesta garantizada, comprador a 99¢, cierre en segundos, fuente de resolución idéntica al METAR auxiliar, ni que el mercado no pueda moverse en contra.

## 14. Calibración histórica

Archivo: `paper/analytics.py`. Se actualiza únicamente con resoluciones oficiales. Un cierre a 99¢ no es prueba meteorológica.

Agrupa por estación, ciudad y global. Corrección máxima ~5 puntos porcentuales. Resultado acotado entre `0.0005` y `0.9995`.

## 15. Modelo pasivo de llegada a 99¢

El bot observa libros sin comprar. Registra si apareció comprador ejecutable a 99¢ en horizontes 5/15/60/300 s. No usa capital; reduce sesgo de entrenar solo con posiciones seleccionadas.

Contexto: clima reciente, ask barato, aceleración de compras a 99¢, reducción de cola, movimientos de otros grados, ciudad, estación, banda de precio.

Priors conservadores sin datos: P(99¢ en 5s)=5%, 15s=10%, 60s=20%, 300s=35%. Probabilidades acumulativas (60s ≥ 15s).

Proyección de flujo:

```text
tiempo_proyectado = (cola_en_99 + acciones_propias) × ventana / compras_reales_en_99
```

Sin flujo comprador real: valor conservador 900 s. Una cola pequeña **no** autoriza por sí sola.

Ensayos pasivos solo en instantáneas de alta confianza con cambios accionables de microestructura (`paper_passive_burst_min_feature_count=2`).

## 16. Rutas de entrada

### 16.1 Lanes de precio

| Lane | Condición ask | Confirmación requerida |
|---|---|---|
| **monotonic** | Cualquiera (prioridad en ranking) | Extremo diario **irreversible** |
| **fast** | ask ≥ 0.97 | Monotónica (ensemble cerrado) |
| **value** | ask < 0.97 | Monotónica obligatoria |
| **anomaly** | maker bid [0.001, 0.70) con outcome sellado | Monotónica + dislocación CLOB |

### 16.2 First-mover (dentro de monotonic)

| Tier | Requisito |
|---|---|
| **contractual** | Lectura contractual fresca (<20 s arrival) confirma umbral |
| **two_source** | ≥2 fuentes en `paper_first_mover_confirmation_sources` |
| **single_source** | 1 fuente en `paper_first_mover_single_sources` |

Fuentes de confirmación (prod): `noaa_aviation_weather`, `checkwx_metar`, `twc_currents_on_demand`, `nws_tgftp_metar`, `synoptic_data`.

Single-source max notional: $5 en prod. Two-source probability mínima: 0.999.

### 16.3 Gate global: monotonic confirmation

`paper_require_monotonic_confirmation=true` → **cierra el carril ensemble/forecast** para autorizar entradas. Toda entrada exige que el extremo del día ya esté registrado e irreversible.

### 16.4 Gates de corroboración simétricos (prod: 20 s cada uno)

Motivación: los dos loss reales (NYC por fuente primaria, Austin por fuente secundaria) fueron lecturas de fuente única sin corroborar.

- `paper_first_mover_single_source_confirmation_seconds=20`: lectura secundaria/rápida sola espera segunda fuente independiente
- `paper_first_mover_primary_confirmation_seconds=20`: lectura primaria/contractual sola espera corroboración secundaria

Comportamiento:
- Si la lectura se revierte antes de la ventana → **nunca dispara**
- Si la ventana expira sin corroboración → **dispara igual** (nunca bloquea indefinidamente)
- Si llega corroboración → promueve a tier two_source

### 16.5 Otros gates de entrada

- `paper_require_primary_source_confirmation=true`
- Ensemble sanity veto (outcome <15% en ensemble fresco → retiene lectura single-source)
- `paper_max_entry_price=0.985` (por matemática de fees round-trip a 99¢)
- Spread ≤ 0.02, libro fresco ≤ 4 s
- `paper_require_rapid_exit_book=true` en prod (salvo first-mover/monotonic que anticipan demanda)
- Exposición por ciudad/fecha ($60), capital deployable ($150 base)
- Quarantine: `paper_quarantined_station_ids=ZGSZ`

## 17. Filtros financieros

```text
fair_price = p
net_edge = p - a - c
EV = p × (1 - a) - (1 - p) × a - c
```

Rechaza si: probabilidad insuficiente, edge < mínimo, EV ≤ 0, datos obsoletos, spread ancho, libro desincronizado, estación no coincide, reglas cambiaron, desacuerdo de fuentes, sin ruta creíble de salida.

Producción (cuando aplica):

```text
Confianza rápida mínima: 0.997
Edge neto mínimo: 0.01
Spread máximo: 0.02
Libro de entrada: máximo 4 segundos
Cola visible máxima en 99¢: 1,000 acciones
Proyección de flujo: máximo 60 segundos
Precio máximo de entrada: 0.985
```

## 18. Selección y ranking

Candidatos permitidos se ordenan por: cercanía a ~96¢, edge neto, probabilidad de salida (5/15/60/300 s), tiempo esperado, burst features, prioridad horaria local, si ya es irreversible, si es first-mover. Bonus monotonic (+0.25), first-mover (+0.20).

Ranking ≠ autorización. Puede evaluar varios grados del mismo evento (exposición correlacionada por ciudad/fecha).

## 19. Capital y exposición

```text
Banca total: $300
Capital operable inicial: $150
Reserva: $0
límite_operable = 150 + PnL_realizado
máximo_por_orden = 20 + max(PnL_realizado, 0) × 0.10
Máximo por ciudad: $60
Máximo por ciudad y fecha: $60
Posiciones simultáneas: sin cuota artificial (0 = ilimitado)
Entradas diarias: sin cuota artificial
```

## 20. Entrada simulada

Motor: `paper/engine.py`.

**Taker inmediata:** cruza mejor ask cuando hay oportunidad válida, profundidad, libro fresco, beneficio neto hacia 99¢.

**Orden maker:** publica por debajo del ask. TTL ~30 s, agresividad tras ~5 s. No se llena solo por coincidencia visual de precio.

## 21. Comisiones

```text
fee_per_share = 0.05 × precio × (1 - precio)
```

Ejemplo a 97¢: `0.05 × 0.97 × 0.03 = 0.001455` por acción.

## 22. Salida a 99¢

Tras llenar compra, arma salida del **100%** a `0.99`.

### Salida GTC maker

Orden resting en 99¢. Cierra cuando el flujo comprador consume cola delante + todas las acciones del bot.

### Salida taker/FOK

Si aparece comprador real a 99¢ con profundidad completa: confirmación mínima ~3 s, libro posterior a entrada, máximo 4 s de antigüedad, FOK completa.

### Stop-loss protector (prod)

```text
paper_stop_loss_enabled=true
paper_stop_loss_price=0.50
paper_stop_loss_confirmation_seconds=45
```

Dispara cuando el mejor bid real se sostiene ≤50¢ durante 45 s en libro fresco. La venta ejecuta al **bid real del momento**, no al precio de disparo.

**Bypass por estación:** antes del conteo por precio, verifica si la fuente de la posición (primaria o propia) todavía confirma monotónicamente la entrada. Si sí, **omite** el stop-loss ese ciclo. Una caída de precio por iliquidez no es evidencia de dato malo; solo una reversión real en la lectura debe forzar salida.

## 23. Por qué una posición puede tardar horas

Predicción meteorológica ≠ liquidez. El bot no puede fabricar compradores, profundidad ni cola consumida. Si el bid se queda en 95¢, la posición permanece abierta porque la estrategia exige 99¢.

## 24. Resolución final

Consulta Gamma incluso cuando el mercado desaparece del discovery activo. Resuelto inequívocamente cuando: Gamma marca cerrado, un outcome ≥0.999, todos los demás ≤0.001. Ganador → $1, perdedor → $0.

## 25. Estado paper

Modelos en `paper/models.py`:

- **PaperSignal** — mercado, token, outcome, probabilidad, edge, EV, motivos, modelo, tier first-mover, fuentes
- **PaperOrder** — BUY/SELL, precio, acciones, cola, TTL, estado
- **PaperPosition** — acciones, cost basis, P&L, bid/ask, profundidad 99¢, estado de salida
- **PaperClosedTrade** — entrada, salida, comisiones, P&L, duración, motivo
- **PaperAccount** — cash, equity, capital, P&L, wins/losses

## 26. Persistencia

### Checkpoint local

```text
/var/lib/weather-trader/paper-state.json
```

Escritura atómica (temp → permisos 0600 → rename). Fuente principal de recuperación tras reinicio.

### PostgreSQL

Auditoría asíncrona. Cola de 16 lotes, coalesce ~500 ms. Si PostgreSQL tarda, el ciclo continúa.

Tablas: `markets`, `outcomes`, `resolution_specs`, `rule_versions`, `weather_observations`, `signals`, `orders`, `fills`, `positions`, `risk_snapshots`, `resolutions`, `incidents`, `model_predictions`, `orderbook_snapshots`, `orderbook_deltas`.

Retención auditoría: ~72 h (base 1 GB).

## 27. Telegram

`notifications/telegram.py`. Cola async, no bloquea hot path.

Notificaciones: entrada, venta, pérdida, liquidación, resumen diario.

Comandos (solo lectura): `/start`, `/estado`, `/hoy`, `/posiciones`, `/ordenes`, `/ayuda`.

## 28. Frontend

Panel React en `frontend/`. Consume FastAPI vía túnel SSH.

Componentes principales:

- `App.tsx` — layout del desk
- `StationHeader.tsx` — salud y tema
- `BotControls.tsx` — refresco manual
- `PnlStrip.tsx` — banca, P&L, capital
- `WeatherMarketsPanel.tsx` — mercados del día
- `PositionsPanel.tsx` — posiciones abiertas
- `ClosedTradesTable.tsx` — historial
- `PnlChart.tsx` + `PerformanceCalendar.tsx` — rendimiento
- `SkyBackdrop.tsx` — fondo temático

Hooks: `useBotState.ts` (polling), `useTheme.ts`, `useCountUp.ts`.

Frecuencias: catálogo ~60 s, salud ~5 s, cuenta/posiciones/trades ~3 s.

Las posiciones abiertas no se filtran solo por fecha del navegador (pueden ser del día siguiente en Asia).

## 29. Shadow-live y live

### Paper

Simula compra, venta, cola, profundidad, comisiones, P&L, liquidación.

### Shadow-live (`paper_shadow_live_enabled=true`)

`DryRunExecutionRouter` valida cada fill paper como intent real: token, tick size, neg-risk, precio, acciones, profundidad, frescura, notional, WebSocket, idempotencia. **No transmite.**

### Live router

`execution/live.py` — adaptador autenticado CLOB. Producción:

```text
LIVE_EXECUTION_ENABLED=false
LIVE_MANUAL_APPROVAL=false
Máximo live total: $10
Máximo live por orden: $1
```

## 30. Readiness y observabilidad

`/healthz`: estado, modo ejecución, discovery, ciclo, latencia reacción, WebSockets, tokens, libros frescos/desincronizados, proveedores meteorológicos, cola PostgreSQL, posiciones huérfanas, blockers shadow-live.

`/metrics`: Prometheus.

## 31. Despliegue y seguridad del VPS

Servicio: `backend/deploy/weather-trader.service`.

- Usuario `weathertrader`, reinicio automático
- Hardening: `NoNewPrivileges`, `PrivateTmp`, filesystem protegido
- Escritura solo en `/var/lib/weather-trader`
- API en `127.0.0.1:8080`
- Secretos en `/etc/weather-trader.env` (fuera del repo)
- SSH dedicado: `~/.ssh/claude_weathertrader`
- Release: `/opt/weather-trader/releases/<timestamp>` → symlink `current`
- Código corre desde venv de la release activa

Despliegue manual de un archivo:

```text
scp → install -m 0644 en <release>/backend/src/
<release>/venv/bin/pip install --force-reinstall --no-deps .
systemctl restart weather-trader.service
```

Validación:

```text
systemctl is-active weather-trader.service
curl -fsS http://127.0.0.1:8080/healthz
```

Panel local:

```text
ssh -N -L 8080:127.0.0.1:8080 root@185.99.255.238
corepack pnpm exec vite --host 127.0.0.1
```

## 32. Configuración de producción destacada

Archivo: `backend/deploy/weather-trader-checkpoint.conf`.

```text
PAPER_CYCLE_SECONDS=3
PAPER_WEATHER_REFRESH_SECONDS=30
PAPER_HOT_WEATHER_REFRESH_SECONDS=3 / 8 estaciones
PAPER_FAST_WEATHER_REFRESH_SECONDS=15 / 25 estaciones
PAPER_MARKET_STREAM_MAX_TOKENS=400 × 8 conexiones
PAPER_CURRENT_DATE_ONLY=true
PAPER_MAX_ENTRY_PRICE=0.985
PAPER_REQUIRE_MONOTONIC_CONFIRMATION=true
PAPER_FIRST_MOVER_*_CONFIRMATION_SECONDS=20
PAPER_STOP_LOSS_PRICE=0.50 / 45s
PAPER_FORECAST_SANITY_VETO_MIN_OUTCOME_PROBABILITY=0.15
PAPER_REQUIRE_RAPID_EXIT_BOOK=true
PAPER_SHADOW_LIVE_ENABLED=true
CHECKWX_DAILY_REQUEST_BUDGET=250000
OPEN_METEO_DAILY_WEIGHTED_CALL_BUDGET=140000
LIVE_EXECUTION_ENABLED=false
```

## 33. Ejemplo completo de operación

Mercado: *Will the highest temperature in Paris be 30°C on August 21?* — outcome `No`.

1. **Discovery:** Gamma entrega market ID, token No, reglas, fuente, liquidez.
2. **Reglas:** Paris, Europe/Paris, 2026-08-21, Celsius, LFPB, máxima exacta 30°C.
3. **Clima:** máxima observada 28°C → aún no irreversible para `No` a 30°C.
4. **Probabilidad:** P(No) ≈ 0.9945 → rechazado si mínimo es 0.997.
5. **Libro:** bid 0.96, ask 0.97, sin flujo a 99¢ → sin ruta rápida.
6. **Observación:** máxima sube a 31°C (irreversible para `No` a 30°C) → P(No) → 0.998+.
7. **Burst:** compras a 99¢ aceleran, cola baja, tiempo proyectado 20 s → pasa gate de flujo.
8. **Riesgo:** capital, exposición París, edge neto, comisiones → OK.
9. **Compra:** ~20 acciones a 0.97.
10. **Salida:** SELL completo a 0.99; FOK cuando aparece bid real con profundidad.
11. **P&L:** proceeds − cost_basis → actualiza cash, checkpoint, PostgreSQL, Telegram, frontend.

## 34. Invariantes que otra IA debe respetar

- No implementar copytrading ni usar el referente como señal
- No prometer ganancias o cierres en segundos
- No leer ni imprimir `.env` ni secretos
- No activar live sin autorización explícita del usuario en el turno actual
- No inventar fills ni confundir ask 99¢ con bid ejecutable
- No cerrar sin profundidad completa o resolución inequívoca
- No usar `float` para dinero
- No ignorar fecha local, estación, unidad, redondeo ni `hourly_data_only`
- No mezclar duplicados NOAA/CheckWX como fuentes independientes
- No tratar salida a 99¢ como prueba meteorológica
- No usar PostgreSQL en el hot path
- No eliminar métricas/posiciones sin autorización
- No relajar filtros solo para igualar volumen del referente
- No reactivar `paper_require_monotonic_confirmation=false` sin pedido explícito
- Mantener paper/shadow mientras live no esté autorizado

## 35. Limitaciones conocidas

El sistema no puede garantizar imitar al referente: fuente exacta, latencia, infraestructura, datos privados, seguidores, posición en cola, órdenes no llenadas, pérdidas no observadas.

Cuellos de botella estructurales: retraso de estación, latencia de proveedor, falta de comprador a 99¢, cola, profundidad, resolución contractual ≠ METAR auxiliar, correcciones oficiales.

La arquitectura separa tres preguntas:

1. ¿La predicción meteorológica es buena?
2. ¿La operación tiene valor económico?
3. ¿Existe ruta realista para venderla a 99¢?

Una operación solo se autoriza cuando las tres respuestas son suficientemente favorables — y con los gates de 2026-08-31, la primera exige certeza física (extremo irreversible), no probabilidad de pronóstico.
