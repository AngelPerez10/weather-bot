# Run the paper/shadow bot on this Windows machine (no VPS).
#
# Applies the same non-secret production settings the VPS got from
# deploy/weather-trader-checkpoint.conf, plus the values that used to live only
# in the VPS's /etc/weather-trader-overrides.env, and keeps state outside the
# repository. Secrets (API keys, Telegram) go in backend/.env, which the
# settings loader reads by itself; this script never opens it.
#
# Usage (from backend/):  .\scripts\run-local.ps1
param(
    [string]$DataDir = (Join-Path $env:LOCALAPPDATA "weather-trader"),
    [int]$Port = 8080
)
$ErrorActionPreference = "Stop"

$backend = Split-Path -Parent $PSScriptRoot
# python.exe en vez del lanzador weather-trader.exe: Smart App Control de
# Windows bloquea ese .exe sin firmar ("Una directiva de Control de
# aplicaciones bloqueó este archivo") y no el intérprete.
$exe = Join-Path $backend ".venv\Scripts\python.exe"
if (-not (Test-Path $exe)) {
    throw "No existe $exe. Crea el entorno primero (ver backend/docs/local.md)."
}
New-Item -ItemType Directory -Force $DataDir | Out-Null

# 1) Production drop-in: every `Environment=NAME=VALUE` line.
$conf = Join-Path $backend "deploy\weather-trader-checkpoint.conf"
foreach ($line in Get-Content $conf) {
    if ($line -match '^\s*Environment=([A-Z0-9_]+)=(.*)$') {
        [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim(), "Process")
    }
}

# 2) Former /etc/weather-trader-overrides.env values (11-Sept configuration,
#    AGENTS.md (u)) and local-machine specifics. These win over step 1.
$local = [ordered]@{
    WEATHER_TRADER_EXECUTION_MODE                             = "paper"
    # No PostgreSQL on this machine: the local checkpoint is the record.
    WEATHER_TRADER_DATABASE_ENABLED                           = "false"
    WEATHER_TRADER_LIVE_EXECUTION_ENABLED                     = "false"
    # Capital simulado total. Aportar la diferencia una sola vez al recuperar
    # la cuenta anterior, sin convertir la aportación en beneficio.
    WEATHER_TRADER_PAPER_BANKROLL                             = "1000"
    WEATHER_TRADER_PAPER_BANKROLL_TOP_UP_FROM                 = "300"
    WEATHER_TRADER_PAPER_DEPLOY_LIMIT                         = "1000"
    # Conservar los umbrales nominales de riesgo de la banca de 300 USD.
    WEATHER_TRADER_PAPER_DAILY_LOSS_FRACTION                  = "0.015"
    WEATHER_TRADER_PAPER_LIMIT_OPEN_DAILY_RISK                = "true"
    # El tope diario de 15 USD permite hasta 5 USD por nueva compra con comisión.
    # Siempre se exige también el lote mínimo del libro.
    WEATHER_TRADER_PAPER_DAILY_RISK_SLOTS                     = "3"
    WEATHER_TRADER_PAPER_MIN_ORDER_NOTIONAL                   = "5"
    WEATHER_TRADER_PAPER_STATION_DAY_LOSS_FRACTION            = "0.03"
    # Sólo operar tras una lectura decisiva de la fuente del contrato.
    WEATHER_TRADER_PAPER_REQUIRE_CONTRACTUAL_SEAL             = "true"
    WEATHER_TRADER_PAPER_FIRST_MOVER_SECONDARY_ENABLED        = "false"
    WEATHER_TRADER_PAPER_FORECAST_ENSEMBLE_ENABLED            = "false"
    WEATHER_TRADER_PAPER_ALLOW_ENSEMBLE_CONFIRMATION          = "false"
    WEATHER_TRADER_PAPER_PROBABILISTIC_ENTRY_ENABLED          = "false"
    # Parámetros conservados para pruebas del perfil de pronóstico.
    # Clave vacía = plan gratuito de Open-Meteo (la del .env devolvía 401).
    WEATHER_TRADER_OPEN_METEO_API_KEY                          = ""
    WEATHER_TRADER_OPEN_METEO_ENSEMBLE_BASE_URL                = "https://ensemble-api.open-meteo.com"
    # El plan gratuito corta en ~10,000 llamadas ponderadas/día (429). Con
    # refresco cada 10 min se agotaba a media tarde y el pronóstico moría;
    # cada 30 min alcanza para todo el día y el extremo observado se sigue
    # fusionando en vivo con el pronóstico guardado.
    WEATHER_TRADER_PAPER_FORECAST_REFRESH_SECONDS              = "1800"
    WEATHER_TRADER_PAPER_FORECAST_MAX_AGE_SECONDS              = "3600"
    WEATHER_TRADER_OPEN_METEO_DAILY_WEIGHTED_CALL_BUDGET       = "9000"
    # Respaldo gratuito de NOAA (NBM, EE.UU. y Panamá) donde Open-Meteo no
    # tenga pronóstico; ~28 MB por ciclo horario, piso propio de 0.97.
    WEATHER_TRADER_NBM_ENABLED                                 = "false"
    WEATHER_TRADER_PAPER_PROBABILISTIC_ENTRY_MIN_PROBABILITY   = "0.95"
    # Margen mínimo propio del carril de pronóstico (decisión del usuario,
    # 2026-11-23). Antes no se aplicaba con p >= 0.94 y entraba con 0.5-2.5c.
    WEATHER_TRADER_PAPER_PROBABILISTIC_ENTRY_MIN_NET_EDGE      = "0.02"
    WEATHER_TRADER_PAPER_PROBABILISTIC_RECENT_HISTORY_DAYS     = "7"
    WEATHER_TRADER_PAPER_PROBABILISTIC_MAX_ENSEMBLE_SHARE_ALREADY_WRONG = "0.25"
    WEATHER_TRADER_PAPER_TAKER_SIMULATION_LATENCY_MS           = "250"
    # Agrupar los cambios del libro sin alterar la latencia simulada de la compra.
    WEATHER_TRADER_PAPER_MARKET_REACTOR_COALESCE_MS           = "20"
    # Resolution URLs the health check may prove reachable. Since Nov 2026 the
    # daily markets name aviationweather.gov; the rest are the older wordings.
    WEATHER_TRADER_ALLOWED_RESOLUTION_HOSTS                   = "aviationweather.gov,www.weather.gov,www.wunderground.com,weather.gov.hk,www.weather.gov.hk"
    WEATHER_TRADER_HOST                                       = "127.0.0.1"
    WEATHER_TRADER_PORT                                       = "$Port"
    WEATHER_TRADER_PAPER_PROBABILISTIC_ENTRY_MAX_ORDER_NOTIONAL = "5"
    WEATHER_TRADER_PAPER_PROBABILISTIC_ENTRY_MIN_ASK_PRICE    = "0.70"
    # 2026-11-29 (decisión del usuario tras Atlanta, que entró a las 10:08
    # locales con toda la tarde por delante): máximas desde las 13h locales.
    WEATHER_TRADER_PAPER_FORECAST_MIN_LOCAL_HOUR_MAXIMUM      = "13"
    WEATHER_TRADER_PAPER_FORECAST_MIN_LOCAL_HOUR_MINIMUM      = "0"
    WEATHER_TRADER_PAPER_CHECKPOINT_PATH                      = (Join-Path $DataDir "paper-state.json")
    WEATHER_TRADER_PAPER_DECISION_JOURNAL_PATH                 = (Join-Path $DataDir "paper-audit.sqlite3")
    # Registro de la carrera: libro del token ganador en el instante en que un
    # reporte decide un rango (punto 1, 2026-11-24). Pocas filas al día.
    WEATHER_TRADER_PAPER_RACE_LOG_PATH                        = (Join-Path $DataDir "race-log.jsonl")
    WEATHER_TRADER_PAPER_CONFIRMATION_STUDY_PATH              = (Join-Path $DataDir "confirmation-study.sqlite3")
    WEATHER_TRADER_MIRROR_CHECKPOINT_PATH                     = (Join-Path $DataDir "mirror-state.json")
    WEATHER_TRADER_DISTRIBUTION_CHECKPOINT_PATH               = (Join-Path $DataDir "distribution-state.json")
    WEATHER_TRADER_WEATHER_CACHE_CHECKPOINT_PATH              = (Join-Path $DataDir "weather-cache.json")
}
foreach ($entry in $local.GetEnumerator()) {
    [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value, "Process")
}

Write-Host "Estado paper en: $DataDir"
Write-Host "API en http://127.0.0.1:$Port/healthz  (Ctrl+C para detener)"
Set-Location $backend
& $exe -m weather_trader api
