# Weather Bot — instrucciones persistentes

## Propósito y comunicación

- Este repositorio contiene un bot de mercados diarios de temperatura de Polymarket.
- Habla con el usuario en español y explica resultados con evidencia concreta.
- No prometas apuestas seguras, ganancias garantizadas ni que una operación se cerrará en segundos.
- El wallet `0x6011655c4afb76f36dd1b08a137a1ba73466b31e` es solamente un referente de investigación. Nunca implementes copytrading ni uses sus operaciones como señal de entrada.

## Seguridad de secretos — regla estricta

- Nunca abras, leas, imprimas, busques, compares, copies, descargues ni transmitas `.env`, `backend/.env`, `/etc/weather-trader.env`, sus respaldos, `/proc/*/environ` o archivos equivalentes.
- Nunca muestres claves de API, tokens de Telegram, URLs de PostgreSQL, frases semilla, claves privadas, credenciales CLOB ni contenido de la llave SSH.
- `backend/.env.example` sólo puede contener nombres y valores ficticios; jamás copies valores reales allí.
- Puedes pasar la ruta de una llave a `ssh`/`scp`, pero no leerla. El servicio puede consumir su `EnvironmentFile` mediante systemd; no lo cargues manualmente en una terminal para inspeccionarlo.
- Si una tarea exige conocer un secreto, indica únicamente el nombre de la variable y pide al usuario que la configure. Valida después mediante `/healthz` o endpoints redactados.
- No uses `Invoke-Expression`, scripts PowerShell temporales, comandos codificados ni patrones `curl | sh`. Usa scripts versionados del repositorio y comandos explícitos.

## Estado e intención actuales (actualizado 2026-08-20)

- El modo autorizado es `paper/shadow`; `shadow-live` valida órdenes con forma real, pero no mueve dinero.
- Existe un router CLOB autenticado en `backend/src/weather_trader/execution/live.py`, pero live debe permanecer deshabilitado. No lo actives ni envíes órdenes reales sin una solicitud explícita del usuario en el turno actual y sin superar todos los gates de seguridad, geoblock, reconciliación y límites canary.
- La banca simulada parte de $300; el capital operable objetivo es $150, sin reserva, y crece con ganancias realizadas. El estado efectivo debe verificarse, no asumirse.
- Se operan mercados de temperatura máxima y mínima correspondientes a la fecha local de cada ciudad/estación, no exclusivamente a la fecha de Ciudad de México.
- La estrategia busca evidencia meteorológica independiente y movimientos rápidos hacia 99¢. Puede considerar entradas entre 70¢ y 98.5¢, pero siempre conserva filtros de confianza, edge, libro fresco, spread, liquidez y exposición.
- La salida objetivo es vender la posición completa a 99¢. En paper debe existir ejecución realista; no inventes fills ni cierres. La liquidación a $1/$0 sólo procede con resultado inequívoco del mercado.
- No limites el análisis a una apuesta por ciudad: distintos grados del mismo evento pueden evaluarse, respetando exposición correlacionada.
- Fuentes: Gamma y CLOB WebSocket para mercados/libros; Weather Underground como fuente contractual cuando las reglas la indiquen; NOAA Aviation Weather, CheckWX y The Weather Company para observaciones; Open-Meteo Professional Ensemble para probabilidad.
- Una fuente secundaria puede activar la ruta `first_mover` sólo bajo las reglas del motor. TWC es comparación/corroboración y no sustituye silenciosamente la fuente contractual.
- CheckWX gratuito tiene presupuesto bajo y no garantiza baja latencia. Open-Meteo sirve pronósticos, no reemplaza una observación oficial ni garantiza anticiparse al mercado.
- PostgreSQL es auditoría asíncrona y no debe bloquear el ciclo. El checkpoint local del VPS conserva el estado paper. La retención debe mantenerse acotada para una base de 1 GB.
- Telegram notifica entradas, ventas, pérdidas y resumen diario; ofrece `/estado`, `/hoy`, `/posiciones`, `/ordenes` y `/ayuda`.

## Arquitectura y fuentes de verdad

- Backend: Python 3.12, FastAPI, SQLAlchemy/asyncpg, WebSocket CLOB y tareas asíncronas en `backend/src/weather_trader/`.
- Motor y estrategia: `paper/engine.py`, `paper/models.py`, `paper/analytics.py` y `runtime.py`.
- Datos meteorológicos: `weather/`; mercado y libro: `discovery/` y `market_data/`; ejecución: `execution/`; API/Telegram: `api/app.py` y runtime.
- Configuración versionada de producción: `backend/deploy/weather-trader-checkpoint.conf`. Los secretos sólo viven fuera del repositorio.
- Despliegue autorizado: `backend/deploy/deploy-shadow-live.ps1`; servicio remoto: `weather-trader.service`; aplicación enlazada a `127.0.0.1:8080`.
- Frontend: Vite/React en `frontend/`. Conserva el diseño existente salvo petición expresa; adapta campos y datos sin rediseñar por iniciativa propia.
- Los documentos de `backend/docs/` ayudan, pero pueden quedar atrasados. Para afirmar qué está implementado, confirma primero el código, las pruebas y `/healthz`.

## Reglas de implementación

- Preserva cambios existentes: el worktree puede estar sucio. No restaures, borres ni sobrescribas trabajo ajeno.
- Usa `rg` para buscar y `apply_patch` para editar. No hagas cambios en `frontend/` cuando la solicitud sea sólo de backend.
- Dinero, precios y probabilidades usan `Decimal`, nunca `float` para lógica financiera.
- Toda ambigüedad de estación, fecha, unidad, zona horaria, fuente o libro debe fallar cerrado y quedar auditada.
- Distingue `observed_at`, recepción del proveedor y recepción local; evita look-ahead y no combines fuentes como si fueran observaciones independientes cuando comparten el mismo METAR.
- No rebajes filtros sólo para igualar el número de operaciones del referente. Diagnostica primero datos, cobertura, latencia, libro y motivos de rechazo.
- No borres base de datos, checkpoint, métricas, posiciones, respaldos ni historial sin autorización explícita. Antes de acciones destructivas, identifica y valida el objetivo exacto y explica la pérdida de datos.
- Una petición de implementación autoriza cambios locales y pruebas, no despliegue al VPS ni activación live salvo que el usuario lo pida expresamente.

## Validación y operación

- Pruebas backend: desde `backend`, ejecuta `python -m pytest -q`; usa Ruff/MyPy según el alcance.
- Frontend: `corepack pnpm typecheck` y `corepack pnpm build`.
- Tras un despliegue autorizado, comprueba `systemctl is-active weather-trader.service` y `curl -fsS http://127.0.0.1:8080/healthz` por SSH sin inspeccionar secretos.
- Verifica como mínimo: estado general, modo paper, conexión WebSocket, frescura de libros, ciclo/reacción, errores meteorológicos, persistencia, resolución, posiciones huérfanas y blockers de shadow-live.
- No confundas `Comprar No 99¢` mostrado por la interfaz con un comprador ejecutable a 99¢: inspecciona bid, ask, profundidad y cola del token correcto.
- Al analizar una operación del referente, usa tiempos on-chain y tiempos de recepción de proveedores. Separa hechos de hipótesis sobre seguidores o fuentes privadas.

## Mantenimiento de este archivo

- Actualiza este `AGENTS.md` en el mismo cambio cuando se modifiquen materialmente la arquitectura, estrategia, fuentes, límites, despliegue, modo de ejecución, almacenamiento o reglas de seguridad.
- Cambia la fecha del bloque de estado y elimina afirmaciones obsoletas; no agregues métricas efímeras ni secretos.
- No lo edites por consultas informativas o cambios cosméticos. Mantén instrucciones estables y enlaza a documentación detallada en vez de convertirlo en un registro interminable.
