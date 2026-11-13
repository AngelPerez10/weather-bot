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

Copia `backend/.env.example` a `backend/.env` y pon tus llaves ahí (nunca en el
repo; `.env` está en `.gitignore`). Sin `WEATHER_TRADER_OPEN_METEO_API_KEY` el
carril de pronóstico, que generaba ~95% de las apuestas, queda sin datos
(`ensemble_forecast_unavailable`). CheckWX, Synoptic y Telegram también se
configuran ahí.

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
vive en el checkpoint local (`paper-state.json`), que siempre fue la fuente de
verdad; lo único que no existe es el espejo de auditoría append-only. Para
reactivarlo: levanta un Postgres, define `WEATHER_TRADER_DATABASE_URL` en `.env`,
corre `.venv\Scripts\alembic upgrade head` y quita esa línea del script.

## 4. Panel

```powershell
cd C:\Users\angee\Dev\Weather-bot\frontend
corepack pnpm install
corepack pnpm exec vite --host 127.0.0.1
```

Abre http://127.0.0.1:5173. Ya no hace falta túnel SSH: Vite reenvía las
peticiones al backend local en el puerto 8080.

El bot sólo opera mientras la PC está encendida y sin suspender.
