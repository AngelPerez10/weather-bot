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
las entradas por pronóstico, Open-Meteo y NBM. CheckWX, Synoptic y Telegram son opcionales.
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

### Capital y riesgo de la simulación

La banca inicial y el límite base de inversión son de **1.000 USD en total**.
El motor reserva 20 USD y el 10 % de los beneficios realizados positivos.
Una cuenta nueva tiene 980 USD disponibles. Al recuperar una cuenta con base
de 300 USD se añaden 700 USD a la caja una sola vez. La aportación conserva
el resultado, las posiciones, las órdenes y los cierres. El motor guarda
la base de 1.000 USD al arrancar. Si falta la base anterior o se encuentra otra
inesperada, las entradas se pausan y se conserva el archivo.

El perfil pausa nuevas señales al acumular 15 USD de pérdidas netas realizadas
en el día de Ciudad de México. La pérdida modelada por estación y fecha se
limita al 3 % de la banca ajustada por resultado realizado (30 USD al inicio).
Las posiciones abiertas pueden generar pérdidas adicionales. La simulación
mantiene 250 ms de latencia para las compras que toman liquidez.

La fuente de resolución del mercado debe haber registrado un extremo que
determine el resultado con el margen de corrección del motor. La comprobación
se repite antes de ejecutar la compra. El motivo `contractual_seal_required`
indica que la evidencia no basta. La espera puede dejar días sin compras y
una corrección del reporte aún puede causar pérdidas.

Comprueba `paper_profile` y `execution_remains_disabled` en
`/v1/execution/readiness`, y caja, reserva y resultado en `/v1/paper/account`.
En `race-log.jsonl` usa sólo `sample=report` con `book_status=fresh` para
medir ofertas al recibir el reporte. Una fila `sample=delayed_book` documenta
la cotización posterior y su demora. Ninguna de esas filas demuestra ejecución.

## 4. Panel

```powershell
cd C:\Users\angee\Dev\Weather-bot\frontend
corepack pnpm install
corepack pnpm exec vite --host 127.0.0.1
```

Abre http://127.0.0.1:5174. Ya no hace falta túnel SSH: Vite reenvía las
peticiones al backend local en el puerto 8080.

El bot sólo opera mientras la PC está encendida y sin suspender.
