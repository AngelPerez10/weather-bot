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

El presupuesto de riesgo conjunto es de 15 USD, un 1,5 % de la banca inicial.
Se resta el coste pendiente de las posiciones abiertas, las compras reservadas
con comisiones y la pérdida neta ya realizada en el día de Ciudad de México.
Un día de ganancias no aumenta el tope. Los costes abiertos se mantienen
al cambiar de día. El límite por estación y fecha es del 3 % de la banca
ajustada. Se aplica el menor de los márgenes disponibles. La caja libre
puede ser mayor que el importe que aún se permite comprometer.

El perfil local divide los 15 USD entre tres para fijar el **máximo de
5 USD por compra** con comisión (`PAPER_DAILY_RISK_SLOTS=3`). Una posición
puede costar menos. El mínimo nominal habitual de la estrategia es de 5 USD
(`PAPER_MIN_ORDER_NOTIONAL`). El lote de acciones de cada libro se respeta
en todas las vías de entrada. El volumen a ese precio, los topes por estación
y cualquier pérdida del día pueden reducir el número de compras posibles.
El bot comprueba el coste antes de reservar y vuelve a comprobar el tope al
ejecutar. Una compra que toma liquidez tiene 250 ms de latencia simulada.

La señal refleja la decisión final según el orden de prioridad. Una orden que
no cabe en el margen diario deja `daily_risk_below_minimum`. Si el lote supera
el máximo por compra queda `order_risk_below_minimum`. La vista Análisis
conserva hasta 12 rechazos recientes por resultado, con el presupuesto y el
mínimo aplicable cuando corresponda. Una orden creada aún puede vencer sin
ejecutarse. El comparador de esperas usa su propio máximo de 10 USD.

La fuente de resolución del mercado debe haber registrado un extremo que
determine el resultado con el margen de corrección del motor. La comprobación
se repite antes de ejecutar la compra. El motivo `contractual_seal_required`
indica que la evidencia no basta. La espera puede dejar días sin compras y
una corrección del reporte aún puede causar pérdidas.

Comprueba `paper_profile` y `execution_remains_disabled` en
`/v1/execution/readiness`, y caja, reserva y resultado en `/v1/paper/account`.

### Detección de mercados y verificación

El [canal de mercado de Polymarket](https://docs.polymarket.com/market-data/realtime-data)
despierta la consulta cuando avisa de un mercado nuevo de temperatura. El aviso
no autoriza entradas. Una consulta de los 24 eventos meteorológicos más recientes
en [Gamma](https://docs.polymarket.com/api-reference/events/list-events-keyset-pagination)
se repite cada 15 s en condiciones normales. También recoge cambios en la
aceptación de órdenes, el libro, la comisión y las reglas. La paginación completa sigue
ejecutándose cada cinco minutos para cubrir omisiones y retirar contratos.
El tiempo de publicación, la red y la indexación de Gamma pueden añadir demora.

Las comprobaciones correctas de la URL contractual vencen a los 30 min.
Se renuevan un poco antes. Si fallan, el primer reintento se programa al
minuto y el intervalo se duplica hasta 30 min, respetando `Retry-After`.
Las lecturas rápidas indican qué estaciones consultar primero. Para
contratos METAR sólo decide el reporte rutinario de AWC. El cliente comparte
un límite de 90 peticiones por minuto entre sus tareas, por debajo del
[máximo de AWC](https://aviationweather.gov/data/api/). Las comprobaciones de URL
priorizan el día local en curso y dejan al menos 30 huecos para las observaciones.
Una verificación aplazada no renueva una prueba anterior.

Cuando AWC devuelve HTTP 429, el cliente interpreta
[`Retry-After`](https://www.rfc-editor.org/rfc/rfc9110.html#name-retry-after)
como segundos o fecha HTTP. Protege ese proveedor entre un minuto y un día.
La petición falla de inmediato con `AviationRateLimited`, cancela sus consultas
hermanas y libera la carga del resto de fuentes. Agotar la cuota local también
aplaza el intento sin dormir hasta el minuto siguiente. Sólo el espaciado normal
puede esperar hasta un segundo. En `/healthz`, `paper_awc_blocked_seconds`
indica cuánto resta del rechazo del servidor, `paper_awc_retry_seconds` incluye
la cuota local y `paper_awc_http_429_count` cuenta rechazos desde el arranque.
Durante el rechazo aparece un aviso en Control y Análisis y el servicio paper
indica estado degradado. Un fallo completo conserva la última actualización correcta.

Si AWC rechaza explícitamente la fecha por estar demasiado lejos en el futuro,
se registra por separado y se vuelve a consultar cerca de la ventana observada
de 48 h, con una nueva comprobación como máximo en seis horas. La ventana
es una estimación para programar reintentos. El enlace sigue bloqueado hasta
que el proveedor responda correctamente. El panel distingue los enlaces
del día local en curso y el total del catálogo.

En `/healthz`, `paper_cycle_ms` mide el ciclo de decisiones y `paper_book_refresh_ms`
mide la conciliación REST que se ejecuta en paralelo. `paper_reactor_wait_ms`
mide con un reloj local monótono desde la primera actualización recibida de
un lote hasta su procesamiento. `paper_reaction_latency_ms` utiliza la hora
del proveedor y queda vacío si ésta está en el futuro. Un cambio de incremento
de precio o un libro desordenado invalida el token hasta confirmar sus
condiciones de negociación por REST.
La ventana local para agrupar mensajes es de 20 ms. Una orden pendiente guarda
la huella de la pregunta, sus reglas, el lado, el identificador de contrato y
la fuente. Si cambian, la orden se cancela con `contract_changed`.

Al cambiar la jornada de una ciudad, el WebSocket conserva los libros comunes
y modifica sus suscripciones por identificador de resultado. Cada alta espera
su propia instantánea. Si el proveedor incluye `epoch` y `seq`, los duplicados no
renuevan el precio. Un salto, un cambio de publicador o la desaparición de la
secuencia obliga a reconstruir ese libro. Los mensajes sin numeración siguen
siendo compatibles. Un mismo identificador asociado a dos mercados se excluye.
En `/healthz`, consulta `paper_stream_added_tokens`, `paper_stream_removed_tokens`,
`paper_stream_awaiting_snapshot`, `paper_stream_resubscriptions` y
`paper_ambiguous_token_count`. El bot agrupa las altas por hora de cierre local
y vuelve a pedir los libros ausentes tras un intervalo completo de latido.
`paper_stream_snapshot_retries` cuenta estos reintentos. La causa y hora de
la última desconexión por conexión activa figuran en `paper_stream_last_disconnect`.

Para combinar liquidez de Sí y No se requieren libros vigentes en ambos lados,
con lote verificado y sincronización completa. La hora de prueba es la más
antigua de ambas confirmaciones. Si sólo está vigente un lado, conserva sus
precios directos. Un ciclo de mantenimiento por sí solo nunca renueva un libro.

Para comprobar los cambios de suscripción con el mismo cliente, ejecuta desde
`backend` con la API local en marcha y el entorno de Python del proyecto activo.
La prueba abre una conexión pública, cambia una parte del catálogo y comprueba
que sigan llegando las instantáneas sin órdenes ni autenticación.

```powershell
python tools/check_market_stream.py --count 100 --replace 16 --settle-seconds 5
```

### Medición independiente

En `race-log.jsonl`, filtra por `version=2`, `sample=report` y `book_status=fresh`.
La muestra toma el libro directo del lado correspondiente a la primera lectura
decisiva del día local. Excluye lecturas anteriores al arranque y cruces históricos.
Se admiten METAR rutinarios y lecturas de un minuto del Observatorio de Hong Kong.
Un extremo diario agregado no da una hora fiable de cruce. `sample=delayed_book`
identifica la primera cotización posterior si faltaba el libro. Una oferta
visible no demuestra que se haya ejecutado una compra.

El archivo `confirmation-study.sqlite3` separa las pruebas con esperas de 0, 2,
5 y 20 s. Cada prueba aplica las reglas del motor a una cuenta vacía, limita
la compra a 10 USD y vuelve a comprobar el precio y la evidencia tras 250 ms.
El precio nunca se persigue al alza. Una muestra con más de un segundo de
retraso se descarta. Si el bot reinicia, las esperas interrumpidas se marcan
como perdidas por reinicio y las compras pendientes de resolución se conservan.
El resultado se calcula al recibir un cierre inequívoco con precios 1 y 0.
Esto mide el efecto de la demora manteniendo hasta liquidación. La cuenta
principal conserva sus propias salidas y su espera para una fuente sin corroborar.

`GET /v1/paper/diagnostics` muestra la actividad desde el arranque, los ensayos
de los últimos 30 días más los pendientes, y hasta 1.000 cierres de la cuenta
principal. La clasificación por ciudad ordena por beneficio realizado neto.
Las ventas parciales cuentan por separado. La etiqueta de cada pérdida recoge
el motivo de salida registrado, sin atribuir causas meteorológicas no verificadas.

## 4. Panel

```powershell
cd C:\Users\angee\Dev\Weather-bot\frontend
pnpm install --frozen-lockfile
pnpm exec vite --host 127.0.0.1
```

Abre [Análisis](http://127.0.0.1:5174/#section-diagnostics). Vite reenvía
las peticiones al backend local en el puerto 8080.

El bot sólo opera mientras la PC está encendida y sin suspender.
