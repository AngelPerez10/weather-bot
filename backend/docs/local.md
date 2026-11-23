# Ejecutar el bot en local (Windows, sin VPS)

Modo paper/shadow únicamente. El live sigue deshabilitado.

## 1. Entorno Python (una sola vez)

```powershell
cd C:\Users\angee\Dev\Weather-bot\backend
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
```

**Smart App Control de Windows bloquea la DLL compilada de SQLAlchemy**
(`ImportError: DLL load failed while importing _collections_cy: Una directiva de
Control de aplicaciones bloqueó este archivo`). Se reinstala en Python puro:

```powershell
$env:DISABLE_SQLALCHEMY_CEXT = "1"
.venv\Scripts\pip install --force-reinstall --no-deps --no-binary sqlalchemy "sqlalchemy==2.1.8"
.venv\Scripts\pip install greenlet
Remove-Item Env:DISABLE_SQLALCHEMY_CEXT
.venv\Scripts\python -m pytest -q
```

## 2. Secretos (opcional, pero define cuánto opera)

El perfil `run-local.ps1` opera con observaciones meteorológicas y desactiva
las consultas a Open-Meteo. CheckWX, Synoptic y Telegram son opcionales.
Configúralos en el archivo local de secretos si los necesitas.

## 3. Arrancar

```powershell
cd C:\Users\angee\Dev\Weather-bot\backend
.\scripts\run-local.ps1
```

El script aplica `deploy/weather-trader-checkpoint.conf`, los valores que antes
vivían en `/etc/weather-trader-overrides.env` del VPS, `EXECUTION_MODE=paper`, y
guarda el estado en `%LOCALAPPDATA%\weather-trader\`. Salud:
`http://127.0.0.1:8080/healthz`.

El script fija `WEATHER_TRADER_DATABASE_ENABLED=false`: no hay PostgreSQL en
local, así que el bot no intenta conectarse y el estado sale `ok`. El historial
vive en el checkpoint local (`paper-state.json`), con respaldo rotativo
`paper-state.json.previous` y muestras de decisiones y cierres en
`paper-audit.sqlite3`. Si el checkpoint no puede restaurarse, el motor pausa las
entradas y conserva el archivo para recuperación. El respaldo puede ser anterior
a la última operación. Compara ambos estados antes de restaurar manualmente.

Comprueba la revisión cargada y el perfil efectivo en `/v1/execution/readiness`.
El perfil configura 250 ms de latencia simulada para tomas de liquidez y limita
la pérdida modelada por estación y día al 10% de la banca ajustada por P&L
realizado. El 10% es un límite paper configurable para estas pruebas.

## 4. Panel

```powershell
cd C:\Users\angee\Dev\Weather-bot\frontend
corepack pnpm install
corepack pnpm exec vite --host 127.0.0.1
```

Abre http://127.0.0.1:5174. Ya no hace falta túnel SSH: Vite reenvía las
peticiones al backend local en el puerto 8080.

El bot sólo opera mientras la PC está encendida y sin suspender.
