# Weather Bot

Monorepo para detectar valor en mercados diarios de temperatura de Polymarket.
Las decisiones se basan en pronósticos ensemble y precios de mercado; la wallet
de referencia se observa de forma independiente y nunca dispara operaciones.

## Desarrollo local

Arranque rápido desde PowerShell, en la raíz del proyecto:

```powershell
.\start-local.cmd
```

Este comando abre un túnel SSH seguro hacia la API privada del VPS y levanta
únicamente el frontend en tu PC. Normalmente usa
`http://127.0.0.1:5173`; si ese puerto pertenece a otro proyecto, selecciona
automáticamente el siguiente puerto libre y lo muestra en la terminal. El
panel controla el bot que corre 24/7 en el VPS; no inicia una segunda
simulación local.

Para detener el frontend y el túnel:

```powershell
.\stop-local.cmd
```

El arranque manual equivalente usa dos terminales:

Backend, terminal 1:

```bash
cd backend
python -m venv venv
venv\Scripts\activate
pip install -e ".[dev]"
python -m wx_bot --mode paper --api
```

API: `http://localhost:8787` · docs: `http://localhost:8787/docs`

Frontend, terminal 2:

```bash
cd frontend
pnpm install
pnpm run dev
```

Monitor: `http://localhost:5173` (Vite + React + Tailwind)

El backend es la fuente de verdad. El frontend solo observa (poll cada 5s).

## Flujo paper

1. Gamma descubre todos los mercados diarios compatibles.
2. La geocodificación automática resuelve ciudades nuevas y Open-Meteo obtiene
   pronósticos ensemble en lote.
3. Los libros YES y NO se mantienen por WebSocket, con REST como respaldo.
4. Todas las oportunidades se ordenan por edge ajustado a probabilidad,
   spread y profundidad antes de asignar capital.
5. El simulador soporta entradas y salidas parciales, inventario YES/NO y
   órdenes resting con cola, cancelación y repricing.
6. Tres embudos de markout separan las señales taker hipotéticas, las
   cotizaciones maker elegibles que no se presumen llenadas y los fills reales
   maker/taker a 5 min, 30 min y 2 h.
7. Un detector de solo lectura vigila canastas exhaustivas de buckets; nunca
   opera si el paquete no cuesta menos de $1 después de fees.

Los contratos se normalizan con la precisión indicada por sus reglas. Como la
fuente oficial reporta grados enteros, un bucket `32°C` representa
`[31.5, 32.5]`, `78-79°F` representa `[77.5, 79.5]°F` y las colas también
incluyen medio grado. Así, las probabilidades de todos los resultados
exhaustivos suman 100% sin huecos artificiales.

El perfil paper `yes_micro_ladder_v2` reproduce la mecánica observable de la
cuenta de referencia: objetivo de 85% del capital comprometido en YES, entradas
de $1, fills parciales de centavos, hasta 20 acumulaciones por posición y varias
bandas de una ciudad/día. La capa maker explora hasta 16 mercados YES con
microórdenes de $0.50, por lo que reserva como máximo $8 antes de los demás
límites de cartera; ampliar cobertura no reduce el edge mínimo ni presume
fills. NO exige un edge mayor y permanece desactivado en el forward test actual;
el market maker no abre inventario NO nuevo. Las salidas
usan objetivos acumulativos de 25%, 50% y 75%, combinando movimiento absoluto y
retorno relativo, y conservan un remanente salvo invalidación, trailing stop o
settlement. `/api/state` expone la configuración y `profile_metrics`.

Las órdenes resting abiertas cuentan como capital reservado. La ejecución real
permanece bloqueada hasta validar la simulación y configurar explícitamente las
credenciales de firma.

El análisis reproducible de la cuenta de referencia, sus sesgos contables y los
cambios derivados está en
[`docs/JJAVI_STRATEGY_AUDIT_2026-07-30.md`](docs/JJAVI_STRATEGY_AUDIT_2026-07-30.md).

El paper descuenta la curva taker de Weather (5% de tasa protocolaria,
`shares × rate × price × (1-price)`) en entradas y salidas taker; las órdenes
maker tienen fee cero. El valor se lee del `feeSchedule` de cada mercado y 5%
solo se conserva como fallback. El panel y `/api/state` reportan `fees_paid`.

El recorder de investigación usa `DATABASE_URL` (PostgreSQL) cuando está
configurado. SQLite queda únicamente como fallback local/legado para no perder
datos antes de una migración verificada. Los cortes comprimidos contienen las
decisiones taker y los mercados maker seleccionados para replay; no forman
parte del PnL y se retienen 90 días. `/api/state.research_recorder` identifica
el backend activo y cualquier fallo de escritura.
Desde el esquema 2, cada candidato conserva además p10/p50/p90, unidad y
límites normalizados del contrato, lo que permite volver a calcular
probabilidades después de cambios de parser o calibración.
Las nuevas órdenes maker solo se colocan cerca del mejor bid cuando el edge
completo sobrevive; límites muy por debajo del libro no cuentan como
oportunidades ejecutables ni inflan el markout hipotético.
Cada precio se ajusta al `minimum_tick_size` vigente del mercado
(`0.1`, `0.01`, `0.001` o `0.0001`). El valor se siembra desde Gamma, se
confirma en el libro CLOB y se actualiza con `tick_size_change` por WebSocket.
El paper rechaza cualquier límite fuera de esa cuadrícula igual que lo haría
Polymarket; esto evita simular órdenes imposibles como 5.1¢ cuando el tick es
1¢.
Si el tick cambia mientras una orden está abierta, la estrategia invalida la
prioridad antigua, cancela con la latencia paper configurada y vuelve a cotizar
en la nueva cuadrícula. `/api/forward-test` verifica continuamente ticks,
quotes obsoletos y órdenes cruzadas que permanezcan abiertas más de 30 s; los
dos últimos invariantes bloquean el veredicto live cuando corresponde.
`/api/state.last_cycle.maker_funnel` explica cuántos mercados pasan cada etapa:
pronóstico+libro, horizonte, estación, liquidez, precio+edge, selección y orden
BUY abierta. El panel local presenta ese embudo para no confundir una detección
con una oportunidad realmente cotizable.
Cuando `WX_MAKER_REQUIRE_RECENT_SELL_FLOW=true`, un libro sin ventas públicas
recientes puede dejar el embudo en cero de forma intencionada. La opción
`WX_MAKER_FLOW_EXPLORATION_ENABLED` permite únicamente en paper un sondeo maker
pequeño y acotado para medir ese caso; nunca se usa con fondos reales.
Cada sondeo caduca a los 1.200 segundos y activa 1.800 segundos de cooldown por
token, evitando inmovilizar la única plaza de exploración en un libro silencioso.
El forward test también separa el embudo posterior a colocar la orden:
`observed_trade_events` cuenta prints públicos del token,
`marketable_trade_events` cuenta solo los que alcanzaron el límite y
`queue_consumed_shares` mide cuánto volumen absorbió la cola conservadora.
Después de ocho horas-orden sin fills, las alertas distinguen mercado sin
flujo, precio no alcanzado y cola aún no agotada; ninguna de estas métricas se
presenta como fill o PnL.
Los endpoints `/api/performance/markouts`,
`/api/performance/maker-quote-markouts`,
`/api/performance/fill-markouts`, `/api/performance/research` y
`/api/performance/arbitrage` exponen estas mediciones sin autorizar ejecución
real.

`/api/forward-test` es el informe conservador de validación. Separa:

- PnL realizado, PnL abierto, fees y drawdown contables.
- Markouts de fills reales, que sí miden selección adversa.
- Markouts de cotizaciones que nunca llenaron, que no son PnL ni prueba de
  ejecución.
- Salud del worker/WebSocket, rotación de órdenes, calibración, alertas y las
  12 puertas objetivas que bloquean live.

También puede auditarse el mismo estado directamente en el VPS, sin
modificarlo:

```bash
cd /opt/weather-bot
set -a
source /etc/weather-bot.env
set +a
venv/bin/python backend/scripts/forward_test_report.py \
  /var/lib/weather-bot/state.json --bank 350 --worker-status running
```

El recorder comprimido de PostgreSQL puede analizarse fuera del worker sin
asumir fills:

```bash
venv/bin/python backend/scripts/analyze_research_replay.py \
  DATABASE_URL \
  --horizon-sec 1800 \
  --tolerance-sec 180 \
  --cooldown-sec 1800 \
  --output /tmp/replay-30m.json
```

Para migrar el SQLite legado, el script comprueba cantidad, timestamp máximo y
SHA-256 de cada payload antes de permitir borrar el archivo:

```bash
venv/bin/python backend/scripts/migrate_research_to_database.py \
  /var/lib/weather-bot/research_snapshots.sqlite3
```

El despliegue `deploy/deploy_postgres_research.sh` hace esa verificación,
arranca el worker contra PostgreSQL, exige una escritura nueva saludable y
solo entonces elimina SQLite, su WAL y su SHM. Si cualquiera de esas puertas
falla, restaura código, entorno y base local.

El replay descuenta fees, excluye ticks maker inválidos, separa YES/NO y
maker/taker, y usa entrenamiento/holdout cronológico. Sus quotes maker son
evidencia hipotética de decisión, nunca PnL.
Tambien incluye `probability_weight_sweep`: una sensibilidad del peso
forecast/mercado con el precio de entrada observado fijo. Solo un holdout
positivo y suficientemente grande puede justificar cambiar
`WX_FORECAST_PROBABILITY_WEIGHT`.
El método `WX_FORECAST_PROBABILITY_METHOD=empirical` conserva la masa de los
miembros del ensemble para brackets y se prueba solo en paper hasta disponer
de un holdout maduro.
El mismo informe desglosa markout por horizonte, lado y bandas de precio para
evitar extrapolar el resultado de los tails o de una sola ciudad.

Datos meteorológicos: Open-Meteo y MET Norway, bajo sus condiciones y
requisitos de atribución CC BY 4.0. El bot amplía la dispersión del ensemble y
combina la probabilidad con el mercado.
Además, compara en lote el ensemble global con el pronóstico `Best Match` en
las coordenadas exactas de la estación. No sustituye una fuente por otra:
cuando difieren más de 2°C, ensancha la incertidumbre y reduce el peso del
modelo frente al precio. El panel muestra la referencia local, la diferencia
y la confianza resultante. La auditoría reproducible está en
[`docs/FORECAST_SPATIAL_CROSSCHECK_AUDIT_2026-07-30.md`](docs/FORECAST_SPATIAL_CROSSCHECK_AUDIT_2026-07-30.md).
Después del primer pronóstico válido, su renovación usa
`stale-while-revalidate`: el ciclo continúa con el último ensemble y anchor
válidos —marcados con su antigüedad y confianza degradada— mientras una única
tarea los actualiza en segundo plano. El anchor local también se conserva en
el caché persistente; los datos vencidos más allá de
`WX_FORECAST_STALE_TTL_SEC` nunca se reutilizan.

## Estructura

```text
backend/   Python, estrategia, riesgo, paper, FastAPI
frontend/  Vite + React monitor operativo (estación meteorológica)
```

Estado en `backend/data/`. En filesystems efímeros se pierde al reiniciar.

Para reiniciar paper conservando un respaldo recuperable:

```bash
python backend/scripts/reset_paper_metrics.py
```
