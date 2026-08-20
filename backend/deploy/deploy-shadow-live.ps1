param(
    [string]$IdentityFile = "$env:USERPROFILE\.ssh\quantvps_polymarket",
    [string]$RemoteHost = "root@85.137.171.163"
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$identity = (Resolve-Path -LiteralPath $IdentityFile -ErrorAction Stop).Path
$files = @(
    @{ Local = "backend\src\weather_trader\config.py"; Remote = "weather-trader-config.py" },
    @{ Local = "backend\src\weather_trader\discovery\gamma.py"; Remote = "weather-trader-gamma.py" },
    @{ Local = "backend\src\weather_trader\execution\dry_run.py"; Remote = "weather-trader-dry-run.py" },
    @{ Local = "backend\src\weather_trader\execution\live.py"; Remote = "weather-trader-live.py" },
    @{ Local = "backend\src\weather_trader\execution\__init__.py"; Remote = "weather-trader-execution-init.py" },
    @{ Local = "backend\src\weather_trader\market_data\order_book.py"; Remote = "weather-trader-order-book.py" },
    @{ Local = "backend\src\weather_trader\market_data\websocket.py"; Remote = "weather-trader-websocket.py" },
    @{ Local = "backend\src\weather_trader\paper\engine.py"; Remote = "weather-trader-engine.py" },
    @{ Local = "backend\src\weather_trader\paper\analytics.py"; Remote = "weather-trader-analytics.py" },
    @{ Local = "backend\src\weather_trader\paper\audit.py"; Remote = "weather-trader-audit.py" },
    @{ Local = "backend\src\weather_trader\paper\models.py"; Remote = "weather-trader-models.py" },
    @{ Local = "backend\src\weather_trader\weather\ensemble.py"; Remote = "weather-trader-ensemble.py" },
    @{ Local = "backend\src\weather_trader\weather\wunderground.py"; Remote = "weather-trader-wunderground.py" },
    @{ Local = "backend\src\weather_trader\weather\weather_company.py"; Remote = "weather-trader-weather-company.py" },
    @{ Local = "backend\src\weather_trader\weather\__init__.py"; Remote = "weather-trader-weather-init.py" },
    @{ Local = "backend\src\weather_trader\runtime.py"; Remote = "weather-trader-runtime.py" },
    @{ Local = "backend\src\weather_trader\api\app.py"; Remote = "weather-trader-api-app.py" },
    @{ Local = "backend\deploy\weather-trader-checkpoint.conf"; Remote = "weather-trader-checkpoint.conf" }
)

foreach ($file in $files) {
    $source = Join-Path $repoRoot $file.Local
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
        throw "No se encontró el archivo requerido: $source"
    }
    & scp -q -i $identity $source "${RemoteHost}:/tmp/$($file.Remote)"
    if ($LASTEXITCODE -ne 0) {
        throw "SCP falló para $source"
    }
}

$install = @'
set -eu
release=/opt/weather-trader/current
test -d "$release/backend/src/weather_trader"
install -m 0644 /tmp/weather-trader-config.py "$release/backend/src/weather_trader/config.py"
install -m 0644 /tmp/weather-trader-gamma.py "$release/backend/src/weather_trader/discovery/gamma.py"
install -m 0644 /tmp/weather-trader-dry-run.py "$release/backend/src/weather_trader/execution/dry_run.py"
install -m 0644 /tmp/weather-trader-live.py "$release/backend/src/weather_trader/execution/live.py"
install -m 0644 /tmp/weather-trader-execution-init.py "$release/backend/src/weather_trader/execution/__init__.py"
install -m 0644 /tmp/weather-trader-order-book.py "$release/backend/src/weather_trader/market_data/order_book.py"
install -m 0644 /tmp/weather-trader-websocket.py "$release/backend/src/weather_trader/market_data/websocket.py"
install -m 0644 /tmp/weather-trader-engine.py "$release/backend/src/weather_trader/paper/engine.py"
install -m 0644 /tmp/weather-trader-analytics.py "$release/backend/src/weather_trader/paper/analytics.py"
install -m 0644 /tmp/weather-trader-audit.py "$release/backend/src/weather_trader/paper/audit.py"
install -m 0644 /tmp/weather-trader-models.py "$release/backend/src/weather_trader/paper/models.py"
install -m 0644 /tmp/weather-trader-ensemble.py "$release/backend/src/weather_trader/weather/ensemble.py"
install -m 0644 /tmp/weather-trader-wunderground.py "$release/backend/src/weather_trader/weather/wunderground.py"
install -m 0644 /tmp/weather-trader-weather-company.py "$release/backend/src/weather_trader/weather/weather_company.py"
install -m 0644 /tmp/weather-trader-weather-init.py "$release/backend/src/weather_trader/weather/__init__.py"
install -m 0644 /tmp/weather-trader-runtime.py "$release/backend/src/weather_trader/runtime.py"
install -m 0644 /tmp/weather-trader-api-app.py "$release/backend/src/weather_trader/api/app.py"
install -m 0644 /tmp/weather-trader-checkpoint.conf /etc/systemd/system/weather-trader.service.d/checkpoint.conf

# Install the official authenticated CLOB client, but keep the live adapter
# disabled until credentials, geoblock verification and manual approval exist.
"$release/venv/bin/python3" -m pip install --disable-pip-version-check --no-input "py-clob-client-v2>=1.1,<2"

# Strategy belongs to the versioned systemd drop-in above. Keep the
# administrator-managed env file limited to credentials and operational
# identity so stale values cannot silently override a release. Preserve a
# rollback copy before removing deployment-owned strategy keys.
env_file=/etc/weather-trader.env
if test -f "$env_file"; then
    cp -a "$env_file" "$env_file.backup-$(date -u +%Y%m%dT%H%M%SZ)"
    sed -i \
        -e '/^WEATHER_TRADER_PAPER_[A-Z0-9_]*=/d' \
        -e '/^WEATHER_TRADER_OPEN_METEO_DAILY_WEIGHTED_CALL_BUDGET=/d' \
        -e '/^WEATHER_TRADER_HOST=127\.0\.0\.1$/d' \
        -e '/^WEATHER_TRADER_PORT=8080$/d' \
        -e '/^WEATHER_TRADER_LOG_LEVEL=INFO$/d' \
        "$env_file"
fi

systemctl daemon-reload
systemctl restart weather-trader.service
sleep 8
systemctl is-active weather-trader.service
curl -fsS http://127.0.0.1:8080/healthz
'@

& ssh -i $identity $RemoteHost $install
if ($LASTEXITCODE -ne 0) {
    throw "El despliegue o la verificación remota fallaron."
}
