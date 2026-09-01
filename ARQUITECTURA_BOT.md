# Especificación técnica del Weather Bot

Este documento está pensado para proporcionar a otra IA el contexto técnico y operativo completo del proyecto.

## 1. Resumen ejecutivo

Weather Bot es un sistema asíncrono de investigación y trading simulado para mercados diarios de temperatura de Polymarket.

Su objetivo es detectar contratos meteorológicos con una probabilidad elevada de ganar, especialmente posiciones `No`, comprarlos cuando existe una oportunidad válida y publicar inmediatamente una salida completa a `0.99`.

El bot intenta capturar dos clases de oportunidades:

1. **First mover meteorológico.** Una observación oficial nueva hace que un resultado sea irreversible antes de que el libro de Polymarket termine de reaccionar.
2. **Movimiento rápido de mercado.** El pronóstico mantiene confianza elevada y el libro muestra señales de que el precio podría alcanzar `0.99` rápidamente: compras en 99¢, reducción de cola, cambios de otros grados del mismo evento y comportamiento histórico similar.

Actualmente funciona exclusivamente en `paper/shadow`. Simula órdenes con reglas realistas de profundidad, cola, comisiones y frescura del libro, pero no transmite órdenes reales ni mueve dinero.

El wallet de referencia:

```text
0x6011655c4afb76f36dd1b08a137a1ba73466b31e
```

se utiliza exclusivamente para estudiar patrones generales de precios, horarios y duración. Sus operaciones nunca son una señal de entrada y no existe copytrading.

## 2. Vista general de arquitectura

```mermaid
flowchart LR
    Gamma[Polymarket Gamma API] --> Discovery[Descubrimiento y reglas]
    ClobREST[CLOB REST] --> Books[Libros locales]
    ClobWS[CLOB WebSocket] --> Books

    NOAA[NOAA / Aviation Weather] --> Weather[Reconciliación meteorológica]
    CheckWX[CheckWX METAR] --> Weather
    TWC[The Weather Company] --> Weather
    WU[Weather Underground contractual] --> Weather
    OpenMeteo[Open-Meteo Ensemble] --> Forecast[Distribución probabilística]

    Discovery --> Candidates[Mercados candidatos]
    Books --> Candidates
    Weather --> Candidates
    Forecast --> Candidates

    Candidates --> Signal[Modelo de señal]
    Signal --> Gates[Filtros de entrada]
    Gates --> Risk[Riesgo y capital]
    Risk --> Paper[Motor paper/shadow]

    Paper --> Exit[Venta completa a 0.99]
    Paper --> Checkpoint[Checkpoint local]
    Paper --> Postgres[Auditoría PostgreSQL]
    Paper --> Telegram[Telegram]
    Paper --> API[FastAPI]

    API --> Frontend[React Dashboard]
    API --> Metrics[Prometheus / healthz]
```

El componente central que coordina todo es `backend/src/weather_trader/runtime.py`. No contiene toda la lógica, sino que conecta los proveedores, cachés, modelos, libros, ejecución, persistencia, Telegram y API.

## 3. Tecnologías utilizadas

### Backend

- Python 3.12.
- FastAPI.
- Uvicorn.
- `asyncio`.
- Pydantic 2.
- Pydantic Settings.
- HTTPX asíncrono.
- WebSockets.
- SQLAlchemy 2 asíncrono.
- asyncpg.
- PostgreSQL.
- Alembic.
- Prometheus Client.
- `py-clob-client-v2`.
- ZoneInfo y `tzdata`.
- Pytest.
- Ruff.
- MyPy en modo estricto.

La definición está en `backend/pyproject.toml`.

Redis aparece como dependencia y existe una variable de configuración, pero actualmente no es una dependencia crítica del flujo operativo.

### Frontend

- React 19.
- TypeScript 5.8.
- Vite 6.
- Tailwind CSS 4.
- Lucide React.
- pnpm.

La definición está en `frontend/package.json`.

### Infraestructura

- Ubuntu 24.04.
- VPS.
- systemd.
- Entorno virtual Python.
- PostgreSQL administrado como auditoría.
- Checkpoint JSON local en el VPS.
- Túnel SSH para acceder al panel local.
- Servicio HTTP enlazado únicamente a `127.0.0.1:8080`.

## 4. Estructura principal del backend

### `api/`

Expone la API HTTP usada por el panel y monitoreo.

Archivo principal: `backend/src/weather_trader/api/app.py`.

Endpoints principales:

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

La API no consulta PostgreSQL para cada petición. Lee un modelo en memoria llamado `ReadModel`, actualizado por el runtime.

### `discovery/`

Descubre mercados mediante Gamma API.

Archivos principales:

- `backend/src/weather_trader/discovery/gamma.py`.
- `backend/src/weather_trader/discovery/service.py`.

Responsabilidades:

- Paginar eventos activos.
- Filtrar eventos de temperatura máxima o mínima.
- Extraer los mercados individuales de cada evento.
- Asociar etiquetas `Yes` y `No` con sus token IDs CLOB.
- Registrar liquidez, volumen, fecha de cierre y restricciones.
- Descargar posteriormente mercados cerrados para liquidación.
- Detectar si las reglas cambiaron.

La actualización general de descubrimiento se realiza aproximadamente cada cinco minutos.

### `resolution_rules/`

Convierte las reglas textuales de Polymarket en una especificación determinista.

Archivo: `backend/src/weather_trader/resolution_rules/parser.py`.

Extrae:

- Ciudad.
- Fecha del mercado.
- Zona horaria.
- Estación ICAO.
- Fuente de resolución.
- Unidad Celsius o Fahrenheit.
- Regla de redondeo.
- Ventana local de observación.
- Si se requiere tabla diaria oficial.
- Ambigüedades.

El parser falla cerrado. Si no puede identificar estación, fecha, zona, unidad o redondeo, marca el mercado como no autorizado.

También calcula un hash SHA-256 de las reglas. Si el hash cambia, el mercado queda invalidado hasta volver a comprobarse.

## 5. Interpretación de los contratos

Cada pregunta se convierte en un intervalo matemático.

Ejemplos:

```text
Will the highest temperature be 30°C?
```

representa exactamente 30°C.

```text
Will the highest temperature be between 90-91°F?
```

representa el intervalo 90–91°F.

```text
Will the highest temperature be 29°C or below?
```

representa cualquier resultado menor o igual a 29°C.

```text
Will the highest temperature be 35°C or higher?
```

representa cualquier resultado mayor o igual a 35°C.

El parser se encuentra en `backend/src/weather_trader/signals/temperature_market.py`.

El bot diferencia:

- Temperatura máxima.
- Temperatura mínima.
- Celsius.
- Fahrenheit.
- Mercado exacto.
- Intervalo.
- Límite inferior.
- Límite superior.

Los cálculos internos se realizan con `Decimal`, no con `float`.

## 6. Fecha local de cada mercado

El bot no considera “hoy” exclusivamente desde Ciudad de México.

Para cada mercado:

1. Obtiene la ciudad.
2. Resuelve su zona horaria.
3. Convierte la hora UTC a la hora local de esa ciudad.
4. Compara la fecha local con la fecha escrita en el contrato.

Por ejemplo, si en México aún es 20 de agosto pero en Tokio ya es 21, el bot puede analizar mercados de Tokio del 21.

No debe operar mercados pasados ni mercados de mañana respecto a la ciudad correspondiente.

## 7. Datos del libro de Polymarket

### WebSocket público

El precio reacciona principalmente mediante el WebSocket CLOB.

Archivos:

- `backend/src/weather_trader/market_data/websocket.py`.
- `backend/src/weather_trader/market_data/order_book.py`.

La configuración de producción divide los tokens en:

- Hasta 400 tokens por conexión.
- Hasta cinco conexiones WebSocket.
- Agrupación de eventos durante 50 ms.

El sistema puede cubrir aproximadamente 2,000 tokens simultáneamente.

Cada token mantiene un `LocalOrderBook` con:

- Mejores compradores.
- Mejores vendedores.
- Profundidad por precio.
- Hash del libro.
- Timestamp del exchange.
- Timestamp de recepción.
- Timestamp de validación.
- Estado sincronizado o desincronizado.

### REST

REST se utiliza para:

- Cargar el libro inicial.
- Reparar libros desincronizados.
- Reconciliar periódicamente.
- Evitar depender completamente de mensajes incrementales.

La reconciliación general ocurre aproximadamente cada 30 segundos.

### Ciclo de evaluación

Hay dos caminos:

- Reacción a cambios WebSocket.
- Revisión general de seguridad cada tres segundos.

El WebSocket puede despertar una evaluación sin esperar al siguiente ciclo completo.

## 8. Fuentes meteorológicas

### NOAA Aviation Weather

Es la fuente gratuita general de METAR.

Se utiliza para:

- Obtener observaciones oficiales.
- Cubrir el universo completo de estaciones.
- Mantener historial reciente.
- Detectar METAR y SPECI nuevos.

Existe un grupo prioritario de hasta ocho estaciones consultado aproximadamente cada tres segundos. El resto se actualiza en lotes más lentos.

### CheckWX

CheckWX funciona como acelerador de METAR.

Archivo: `backend/src/weather_trader/weather/checkwx.py`.

Características:

- API REST v2.
- Hasta 25 estaciones ICAO por solicitud.
- Se consume el reporte METAR crudo.
- La temperatura se decodifica localmente.
- Se utiliza el grupo preciso `Txxxx` cuando está disponible.
- Si no existe, utiliza el valor entero del METAR.
- No se confía ciegamente en un campo propietario de condiciones actuales.

La frecuencia se calcula automáticamente según el presupuesto diario:

- Trial 200/día: aproximadamente un lote cada 432 segundos.
- Starter 3,000/día: aproximadamente cada 29 segundos.
- Developer 50,000/día: puede utilizar el mínimo configurado de cinco segundos.
- Business 250,000/día: también queda limitado por el mínimo configurado.

Aumentar el plan reduce el tiempo entre la publicación del reporte y su detección, pero no garantiza adelantarse al mercado.

### The Weather Company

Se utiliza como fuente secundaria y de comparación.

Puede actualizar un grupo prioritario cada diez segundos.

No sustituye automáticamente a la fuente contractual. Sirve para:

- Confirmar una observación.
- Detectar desacuerdos.
- Ayudar a activar una vía experimental de first mover.
- Comparar temperatura con CheckWX y NOAA.

### Weather Underground

Cuando las reglas de Polymarket indican Weather Underground como fuente de resolución, su tabla diaria es la autoridad contractual.

Se utiliza para:

- Confirmar máxima o mínima oficial.
- Validar que la estación correcta haya cruzado un grado.
- Evitar asumir que un METAR auxiliar resolverá exactamente igual.
- Detectar desacuerdos entre fuente contractual y secundaria.

La actualización completa ocurre aproximadamente cada cinco minutos. Las estaciones promovidas pueden revisarse cada diez segundos.

### Open-Meteo Professional Ensemble

Archivo: `backend/src/weather_trader/weather/ensemble.py`.

El bot solicita miembros individuales de varios modelos:

```text
ICON Seamless
GFS 0.25
ECMWF IFS 0.25
Google WeatherNext 2 Ensemble
```

Configuración:

- Lotes de cinco ubicaciones.
- Cuatro solicitudes concurrentes.
- Actualización aproximadamente cada diez minutos.
- Pronóstico válido hasta 15 minutos.
- Mínimo 100 miembros.
- Mínimo tres modelos.
- Corrección máxima de sesgo de 2.5°C.
- Presupuesto de 140,000 llamadas ponderadas diarias.

La concurrencia reduce el tiempo total sin aumentar las llamadas ponderadas.

Open-Meteo sirve para pronóstico probabilístico. No sustituye la observación oficial ni demuestra por sí mismo que una máxima ya sea irreversible.

## 9. Ingesta y deduplicación meteorológica

Cada observación contiene al menos:

```text
station_id
observed_at
received_at
provider_received_at
temperature_original
original_unit
temperature_celsius
source
raw_report
quality_flags
corrected
```

El sistema diferencia cuidadosamente:

- Momento real de observación.
- Momento de publicación o recepción del proveedor.
- Momento en que el bot recibió el reporte.

Esto evita look-ahead y permite medir latencia real.

Las observaciones se deduplican por:

```text
station_id + observed_at
```

Si NOAA y CheckWX entregan exactamente el mismo METAR, la segunda copia no reinicia artificialmente el reloj de first mover.

Para cada estación y fecha local se mantienen:

- Máxima observada.
- Mínima observada.
- Última lectura.
- Hora de la lectura.
- Fuente.
- Retraso del proveedor.
- Retraso de detección.

## 10. Cálculo de probabilidades

El bot tiene dos tipos principales de evidencia.

### Evidencia monotónica

Una máxima diaria nunca puede disminuir y una mínima diaria nunca puede aumentar.

Ejemplo:

```text
Mercado:
¿La máxima será 22°C?

Observación oficial:
La estación ya reportó 25°C.
```

El resultado `Yes` para 22°C ya es imposible. La selección `No` puede tratarse como irreversible, sujeto a fuente, reglas, correcciones, libro y riesgo.

La misma lógica se aplica a intervalos y contratos `or below` u `or higher`.

### Evidencia de ensemble

Cada miembro del ensemble genera una máxima o mínima prevista. El motor cuenta cuántos miembros caen dentro del rango representado.

Si 181 de 182 miembros indican que el contrato `Yes` no ocurrirá:

```text
P(Yes) ≈ 1 / 182
P(No) ≈ 181 / 182
```

Después aplica:

- Ajuste por observación reciente.
- Corrección de sesgo de estación.
- Reglas de redondeo.
- Unidad Celsius o Fahrenheit.
- Calibración histórica.
- Límites de probabilidad.

## 11. Significado de confianza `0.997`

Una confianza de `0.997` significa que el modelo estima aproximadamente 99.7% de probabilidad para el outcome comprado.

No significa:

- Que la apuesta esté garantizada.
- Que exista comprador a 99¢.
- Que cerrará en segundos.
- Que la fuente de resolución no pueda diferir.
- Que el mercado no pueda moverse en contra.

Una predicción meteorológica puede ser correcta y aun así quedar abierta por falta de liquidez.

También puede estar mal calibrada si la estación, unidad, redondeo o fuente contractual no representan lo que el modelo asumió.

## 12. Calibración histórica

Archivo: `backend/src/weather_trader/paper/analytics.py`.

La calibración se actualiza únicamente con resoluciones oficiales.

Un cierre a 99¢ no se considera prueba de que el pronóstico meteorológico fue correcto.

La calibración agrupa resultados por:

- Estación.
- Ciudad.
- Global.

Los grupos más específicos reciben prioridad, mientras ciudad y global funcionan como respaldo.

La corrección máxima aplicada a una probabilidad es de aproximadamente cinco puntos porcentuales. El resultado final permanece acotado entre `0.0005` y `0.9995`.

Esto evita que pocas muestras conviertan una estimación en certeza absoluta.

## 13. Modelo pasivo de llegada a 99¢

El bot observa libros aunque no compre.

Para cada candidato registra si apareció un comprador ejecutable a 99¢ en:

```text
5 segundos
15 segundos
60 segundos
300 segundos
```

Las observaciones pasivas no utilizan capital y reducen el sesgo de entrenar únicamente con posiciones seleccionadas.

El contexto incluye:

- Clima reciente.
- Ask temporalmente barato.
- Aceleración de compras en 99¢.
- Reducción de la cola de salida.
- Movimientos simultáneos de otros grados.
- Ciudad.
- Estación.
- Banda de precio de entrada.

Sus priors conservadores sin suficientes datos son aproximadamente:

```text
P(99¢ en 5s)   = 5%
P(99¢ en 15s)  = 10%
P(99¢ en 60s)  = 20%
P(99¢ en 300s) = 35%
```

Las probabilidades se actualizan con resultados observados y se mantienen acumulativas: la probabilidad a 60 segundos nunca puede ser menor que la de 15 segundos.

### Proyección basada en flujo

La estimación simplificada es:

```text
tiempo_proyectado =
    (cola_delante_en_99 + acciones_propias)
    × ventana_de_flujo
    / compras_reales_en_99
```

Si no existe flujo comprador real a 99¢, utiliza un valor conservador de 900 segundos.

Una cola pequeña ya no autoriza una compra por sí sola. Esto corrige el problema donde un mercado podía entrar porque tenía pocas acciones delante, aunque no existiera flujo comprador y la proyección real fuera 900 segundos.

## 14. Tres vías actuales para una entrada rápida

### Vía 1: first mover irreversible

Puede anticiparse al flujo si:

- Llegó una observación nueva.
- La observación cruzó irreversiblemente el contrato.
- La recepción es suficientemente reciente.
- El retraso del reporte está dentro del límite.
- La estación coincide.
- No existe desacuerdo contractual bloqueante.
- El libro es fresco.
- El spread es válido.
- Hay edge neto.
- Existe capital.

Una sola fuente secundaria permitida está limitada aproximadamente a $5 en paper. Dos fuentes independientes pueden usar el tamaño normal.

### Vía 2: flujo confirmado

Requiere:

- Compras reales acelerándose a 99¢.
- Reducción comprobada de la cola a 99¢.
- Tiempo proyectado dentro de 60 segundos.
- Cola visible total dentro del límite.
- Libro fresco y sincronizado.
- Spread máximo de 2¢.

### Vía 3: modelo pasivo calibrado

Puede entrar cuando el contexto histórico tenga:

- Mínimo de muestras.
- Probabilidad suficiente de llegar a 99¢ en 5 y 15 segundos.
- Clima reciente.
- Microestructura compatible.
- Confianza meteorológica.
- Edge y liquidez.

No abre posiciones artificiales para entrenarse. Aprende observando los libros públicos.

## 15. Filtros financieros

Para una probabilidad `p`, precio de compra `a` y costes `c`:

```text
fair_price = p
net_edge = p - a - c
```

El valor esperado se calcula considerando la ganancia si acierta y el coste si falla:

```text
EV = p × (1 - a) - (1 - p) × a - c
```

La operación se rechaza si:

- La probabilidad es insuficiente.
- El edge es inferior al mínimo.
- El EV no es positivo.
- El pronóstico está obsoleto.
- La observación está obsoleta.
- El spread es demasiado ancho.
- El libro está desincronizado.
- La estación no coincide.
- Las reglas cambiaron.
- Existe desacuerdo de fuentes.
- No queda ganancia neta después de comisiones.
- No existe ruta creíble de salida rápida.

La producción exige aproximadamente:

```text
Confianza rápida mínima: 0.997
Edge neto mínimo: 0.01
Spread máximo: 0.02
Libro de entrada: máximo 4 segundos
Cola visible máxima en 99¢: 1,000 acciones
Proyección de flujo: máximo 60 segundos
```

No existe una banda artificial de entrada de 70–98¢. El rango técnico admite precios entre `0.001` y `0.999`, pero los filtros de beneficio neto, profundidad y confianza bloquean precios absurdos.

## 16. Selección y ranking

Los candidatos permitidos se ordenan considerando:

- Cercanía al precio típico de referencia, aproximadamente 96¢.
- Edge neto.
- Probabilidad de salida a 5, 15, 60 y 300 segundos.
- Tiempo esperado de salida.
- Características de burst.
- Prioridad horaria local.
- Si la observación ya hizo el resultado irreversible.
- Si es first mover.

Esto es ranking, no autorización. Una puntuación alta nunca puede saltarse los filtros obligatorios.

El bot puede evaluar varios grados del mismo evento. Por ejemplo:

```text
Taipei 34°C — No
Taipei 35°C — No
```

son mercados distintos. Sin embargo, ambos cuentan para la exposición correlacionada de Taipei.

## 17. Capital y exposición

La banca paper inicial es:

```text
Banca total: $300
Capital operable inicial: $150
Reserva: $0
```

El límite operativo cambia con el P&L realizado:

```text
límite_operable = 150 + PnL_realizado
```

Si gana, aumenta. Si pierde, disminuye.

El tamaño máximo de una orden en producción parte de aproximadamente $20 y crece gradualmente usando 10% de las ganancias realizadas positivas:

```text
máximo_por_orden = 20 + max(PnL_realizado, 0) × 0.10
```

Otros límites:

```text
Máximo por ciudad: $60
Máximo por ciudad y fecha: $60
Máximo de posiciones simultáneas: sin cuota artificial
Entradas diarias: sin cuota artificial
```

“No limitado” no significa capital infinito. Siguen aplicándose:

- Capital disponible.
- Órdenes pendientes.
- Exposición por ciudad.
- Exposición por ciudad y fecha.
- Precio.
- Profundidad.
- Edge.
- Riesgo.
- Comisiones.

## 18. Entrada simulada

El motor se encuentra en `backend/src/weather_trader/paper/engine.py`.

Puede utilizar:

### Entrada taker inmediata

Cruza el mejor ask simulado cuando:

- Existe una oportunidad rápida válida.
- La profundidad disponible cubre el tamaño.
- El libro está fresco.
- La compra mantiene beneficio neto hacia 99¢.

### Orden maker

Publica una orden por debajo del ask cuando no corresponde cruzar inmediatamente.

La orden:

- Conserva cola delante.
- Tiene TTL.
- Puede expirar.
- Puede cancelarse por clima obsoleto.
- Puede cambiar a agresiva después del tiempo configurado si continúa siendo válida.

Configuración típica:

```text
TTL: 30 segundos
Ventana antes de agresividad: 5 segundos
```

Una orden no se considera llena solamente porque el precio visual coincida. El simulador exige profundidad o flujo compatible.

## 19. Comisiones

La comisión taker simulada por acción utiliza:

```text
fee_per_share = 0.05 × precio × (1 - precio)
```

Ejemplo aproximado en 97¢:

```text
0.05 × 0.97 × 0.03 = 0.001455 por acción
```

El coste de entrada es:

```text
acciones × precio + comisión_entrada
```

El P&L de salida es:

```text
acciones × precio_salida
- comisión_salida
- costo_total_entrada
```

El precio medio mostrado incluye el coste de entrada cuando corresponde.

## 20. Salida a 99¢

Después de llenar una compra, el bot arma inmediatamente una salida por el 100% de las acciones a `0.99`.

No vende la mitad.

Existen dos caminos realistas.

### Salida GTC maker

Simula una orden de venta descansando en 99¢.

Registra:

- Hora de publicación.
- Acciones.
- Cola inicial delante.
- Reducción de cola.
- Compras que consumen la cola.

Solo cierra cuando el flujo comprador posterior consume:

1. La cola que estaba delante.
2. Todas las acciones del bot.

### Salida taker/FOK

Si después de la entrada aparece un comprador real a 99¢ con profundidad suficiente para comprar toda la posición:

- Espera la confirmación mínima de entrada.
- Exige un libro nuevo posterior a la entrada.
- Verifica que el libro tenga máximo cuatro segundos.
- Verifica profundidad completa.
- Simula una venta FOK completa a 99¢.

La confirmación mínima es aproximadamente tres segundos. Esto evita usar la misma instantánea para inventar simultáneamente una compra y una venta.

Si solo existe profundidad para una fracción, no inventa un cierre completo.

## 21. Por qué una posición puede tardar horas

La predicción meteorológica y la liquidez son problemas diferentes.

Una posición puede tener 99.7% de probabilidad meteorológica y aun así no encontrar comprador a 99¢.

El bot no puede fabricar:

- Seguidores.
- Compradores.
- Volumen.
- Profundidad.
- Una cola consumida.
- Una salida retroactiva.

Si el bid se queda en 95¢, la posición permanece abierta porque la estrategia exige 99¢.

Esto hace el paper más realista, pero también significa que no todas las operaciones se cerrarán en segundos.

## 22. Resolución final

El runtime consulta Gamma incluso cuando un mercado desaparece del descubrimiento activo.

Un mercado se considera inequívocamente resuelto únicamente cuando:

- Gamma lo marca cerrado.
- Un outcome tiene precio mínimo `0.999`.
- Todos los demás tienen precio máximo `0.001`.

Entonces:

- Ganador se liquida exactamente a `$1`.
- Perdedor se liquida exactamente a `$0`.

Una interfaz que muestre `Comprar No 99¢` no significa que el contrato ya esté resuelto.

Esto evita confundir un precio indicativo con una resolución oficial.

## 23. Estado paper

Los modelos principales están en `backend/src/weather_trader/paper/models.py`.

### `PaperSignal`

Registra:

- Mercado y token.
- Outcome.
- Probabilidad.
- Precio.
- Edge.
- EV.
- Observación.
- Motivos de aprobación o rechazo.
- Modelo utilizado.
- Probabilidades de salida rápida.
- Cola en 99¢.
- Flujo comprador.
- Proyección de salida.
- Tier first mover.
- Fuentes confirmantes.

### `PaperOrder`

Registra:

- BUY o SELL.
- Precio límite.
- Acciones originales y restantes.
- Cola delante.
- TTL.
- Estado.
- Motivo de cancelación.
- Hash del libro.
- Modelo y fuentes.

### `PaperPosition`

Registra:

- Acciones.
- Precio medio.
- Cost basis.
- P&L no realizado.
- Bid y ask actuales.
- Profundidad a 99¢.
- Cola delante.
- Estado de salida.
- Hora de entrada.
- Probabilidad original.
- Fuente y estación.

### `PaperClosedTrade`

Registra:

- Entrada.
- Salida.
- Acciones.
- Comisiones.
- P&L.
- Duración.
- Motivo del cierre.
- Resultado meteorológico si fue liquidación.

### `PaperAccount`

Registra:

- Cash.
- Equity.
- Capital operable.
- Capital desplegado.
- Capital reservado.
- P&L realizado.
- P&L abierto.
- Ganadas y perdidas.
- Posiciones y órdenes.
- Último ciclo.
- Último clima.
- Errores.

## 24. Persistencia

### Checkpoint local

Archivo en el VPS:

```text
/var/lib/weather-trader/paper-state.json
```

Se escribe atómicamente:

1. Escribe un archivo temporal.
2. Aplica permisos `0600`.
3. Reemplaza el checkpoint anterior mediante operación atómica.

Conserva:

- Cuenta.
- Posiciones.
- Órdenes.
- Historial.
- Métricas.
- Calibración.
- Uso de Open-Meteo.

Es la fuente principal para restaurar rápidamente el estado paper después de un reinicio.

### PostgreSQL

PostgreSQL es auditoría asíncrona, no dependencia del hot path.

Utiliza:

- SQLAlchemy 2.
- asyncpg.
- Sesiones asíncronas.
- Cola de persistencia.
- Coalescencia de actualizaciones.
- Retención limitada.

La cola tiene capacidad para 16 lotes y agrupa cambios durante aproximadamente 500 ms.

Si PostgreSQL tarda varios segundos:

- El ciclo de trading continúa.
- El checkpoint local continúa.
- La escritura queda en cola.
- `/healthz` muestra profundidad, errores y lotes descartados.

Tablas importantes:

```text
markets
outcomes
resolution_specs
rule_versions
weather_observations
signals
orders
fills
positions
risk_snapshots
resolutions
incidents
model_predictions
orderbook_snapshots
orderbook_deltas
```

El estado agregado paper se sobrescribe en `risk_snapshots` usando un ID fijo. Los eventos antiguos se podan.

La retención actual de auditoría es aproximadamente 72 horas para proteger una base pequeña de 1 GB.

## 25. Telegram

Archivo: `backend/src/weather_trader/notifications/telegram.py`.

Telegram funciona fuera del hot path:

- Los mensajes entran en una cola.
- Una tarea asíncrona los envía.
- Un error de Telegram no detiene el bot.
- Si la cola se llena, se registra el descarte.
- Los valores dinámicos se escapan antes de enviarse como HTML.

Notificaciones:

- Entrada ejecutada.
- Venta.
- Pérdida.
- Liquidación.
- Resumen diario.
- Estado operativo.

Comandos:

```text
/start
/estado
/hoy
/posiciones
/ordenes
/ayuda
```

Los comandos son de solo lectura. Telegram no puede activar live ni colocar órdenes.

## 26. Frontend

El frontend consume la API FastAPI.

Archivos principales:

- `frontend/src/App.tsx`.
- `frontend/src/hooks/useBotState.ts`.
- `frontend/src/lib/api.ts`.
- `frontend/src/lib/types.ts`.

Frecuencias:

- Catálogo completo: cada 60 segundos.
- Salud: cada cinco segundos.
- Cuenta, posiciones y operaciones: cada tres segundos.

El panel muestra:

- Banca.
- Dinero en juego.
- P&L realizado y abierto.
- Posiciones.
- Historial.
- Mercados diarios.
- Gráfica.
- Calendario de rendimiento.
- Estado de la API.

El navegador puede estar en México mientras las posiciones corresponden al día siguiente en Asia. Por eso las posiciones abiertas no se filtran usando solamente la fecha del navegador.

## 27. Shadow-live y live

Existen tres conceptos diferentes.

### Paper

Simula compra, venta, cola, profundidad, comisiones, P&L y liquidación.

### Shadow-live

Convierte las decisiones paper en intenciones con forma de orden real y las valida contra:

- Token.
- Tick size.
- Neg-risk.
- Precio.
- Acciones.
- Profundidad.
- Frescura.
- Notional.
- WebSocket.
- Idempotencia.

No transmite la orden.

### Live router

Existe un adaptador autenticado en `backend/src/weather_trader/execution/live.py`.

Está preparado para:

- Firmar órdenes.
- Usar credenciales CLOB.
- Crear órdenes con el SDK.
- FOK y GTC.
- Reconciliar órdenes abiertas.
- Reconciliar trades.
- Detectar IDs duplicados.
- Aplicar límites canary.

Sin embargo, producción mantiene:

```text
LIVE_EXECUTION_ENABLED=false
LIVE_MANUAL_APPROVAL=false
Máximo live total: $10
Máximo live por orden: $1
```

Por tanto, no mueve dinero.

Activar live requiere una petición explícita, credenciales externas, revisión de seguridad, geoblock, reconciliación y evidencia de preparación.

## 28. Readiness y observabilidad

`/healthz` informa:

- Estado del servicio.
- Modo de ejecución.
- Último descubrimiento.
- Duración del ciclo.
- Latencia de reacción.
- WebSockets conectados.
- Tokens suscritos.
- Libros frescos.
- Libros desincronizados.
- Estado de NOAA.
- Estado de CheckWX.
- Estado de TWC.
- Estado de Weather Underground.
- Estado de Open-Meteo.
- Presupuesto meteorológico.
- Cola PostgreSQL.
- Lotes descartados.
- Errores de persistencia.
- Posiciones huérfanas.
- Resoluciones.
- Blockers de shadow-live.

Prometheus está disponible en:

```text
/metrics
```

La preparación formal para live exige, entre otros:

- Mínimo 500 mercados simulados.
- Mínimo 90 días de validación.
- Resultado positivo fuera de muestra.
- Calibración aceptable.
- Sensibilidad de latencia aceptable.
- Revisión de seguridad.
- Aprobación humana.

## 29. Despliegue y seguridad del VPS

El servicio systemd está definido en `backend/deploy/weather-trader.service`.

Características:

- Usuario dedicado `weathertrader`.
- Reinicio automático.
- `UMask=0077`.
- `NoNewPrivileges=true`.
- `PrivateTmp=true`.
- Sistema de archivos protegido.
- Home protegido.
- Módulos y parámetros de kernel protegidos.
- Escritura permitida únicamente en `/var/lib/weather-trader`.
- API enlazada a localhost.

Los secretos se encuentran fuera del repositorio en el EnvironmentFile del VPS. El código, logs y `/healthz` no deben exponerlos.

El despliegue se realiza con `backend/deploy/deploy-shadow-live.ps1`.

Después se valida:

```text
systemctl is-active weather-trader.service
curl -fsS http://127.0.0.1:8080/healthz
```

## 30. Ejemplo completo de operación

Supongamos este mercado:

```text
Will the highest temperature in Paris be 30°C on August 21?
Outcome analizado: No
```

### Paso 1: descubrimiento

Gamma entrega:

- Market ID.
- Token ID de `No`.
- Pregunta.
- Reglas.
- Fuente.
- Liquidez.
- Fecha de cierre.

### Paso 2: reglas

El parser determina:

```text
Ciudad: Paris
Zona: Europe/Paris
Fecha: 2026-08-21
Unidad: Celsius
Estación: LFPB
Tipo: temperatura máxima
Rango Yes: exactamente 30°C
```

### Paso 3: clima

El bot recibe:

```text
Máxima observada: 28°C
Última lectura: 28°C
Ensemble: 182 miembros
181 miembros fuera de 30°C
```

Todavía no es monotónicamente imposible porque la máxima podría subir a 30°C.

### Paso 4: probabilidad

Calcula:

```text
P(No) ≈ 0.9945
```

Si el mínimo rápido es `0.997`, se rechaza.

Más tarde el ensemble cambia:

```text
P(No) = 0.998
```

### Paso 5: libro

El libro muestra:

```text
Bid No: 0.96
Ask No: 0.97
Spread: 0.01
Ask 99¢: 300 acciones
Compras recientes a 99¢: 0
```

Aunque el clima sea bueno, no entra por falta de ruta rápida.

### Paso 6: burst

Segundos después:

```text
Compras nuevas a 99¢: 500 acciones
Cola a 99¢: baja de 300 a 120
Otros grados de París suben
Tiempo proyectado: 20 segundos
```

Ahora puede superar la ruta de flujo confirmado.

### Paso 7: riesgo

Verifica:

```text
Capital disponible
Exposición de París
Exposición París/21-agosto
Tamaño mínimo
Tamaño máximo
Beneficio neto tras comisiones
```

### Paso 8: compra

Compra, por ejemplo:

```text
20.4 acciones a 0.97
```

Registra comisión y cost basis.

### Paso 9: salida

Publica inmediatamente:

```text
SELL 20.4 acciones a 0.99
```

Después de la confirmación mínima, aparece:

```text
Bid real a 0.99 con 30 acciones
Libro posterior a la entrada
Libro fresco
```

Simula una venta FOK completa.

### Paso 10: P&L

Calcula:

```text
proceeds = acciones × 0.99 - comisión_salida
pnl = proceeds - cost_basis
```

Actualiza:

- Cash.
- P&L realizado.
- Límite operable.
- Historial.
- Métricas.
- Checkpoint.
- PostgreSQL.
- Telegram.
- Frontend.

## 31. Invariantes que otra IA debe respetar

Cualquier IA que modifique este proyecto debe conservar estas reglas:

- No implementar copytrading.
- No usar las operaciones del referente como señales.
- No prometer ganancias o cierres en segundos.
- No leer ni imprimir `.env`.
- No transmitir secretos.
- No activar live sin autorización explícita.
- No inventar fills.
- No confundir ask de 99¢ con bid ejecutable de 99¢.
- No cerrar una posición sin profundidad completa o resolución inequívoca.
- No usar `float` para dinero.
- No ignorar fecha local, estación, unidad o redondeo.
- No mezclar duplicados NOAA y CheckWX como fuentes independientes.
- No tratar una salida a 99¢ como prueba meteorológica.
- No usar PostgreSQL dentro del camino crítico.
- No eliminar métricas o posiciones sin autorización.
- No relajar filtros solamente para alcanzar cierta cantidad de apuestas.
- Mantener el modo paper/shadow mientras live no esté autorizado.

## 32. Limitaciones conocidas

El sistema está bien estructurado, pero no puede garantizar imitar el comportamiento del referente porque desconoce:

- Su fuente meteorológica exacta.
- Su latencia de recepción.
- Su infraestructura.
- Si tiene acceso a datos privados.
- Si sus seguidores impulsan el precio.
- Su posición real en la cola.
- Sus órdenes no llenadas.
- Sus pérdidas fuera de las capturas observadas.

Los cuellos de botella que ningún cambio de código puede eliminar totalmente son:

- Retraso de publicación de la estación.
- Latencia del proveedor meteorológico.
- Falta de comprador a 99¢.
- Cola de otras órdenes.
- Profundidad insuficiente.
- Resolución contractual diferente al METAR.
- Cambios bruscos de temperatura.
- Errores o correcciones del reporte oficial.

La arquitectura intenta separar correctamente tres preguntas:

1. ¿La predicción meteorológica es buena?
2. ¿La operación tiene valor económico?
3. ¿Existe una ruta realista para venderla?

Una operación solamente se autoriza cuando las tres respuestas son suficientemente favorables.
