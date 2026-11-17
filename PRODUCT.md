# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Un único operador (el dueño del bot), en español, que deja el panel abierto en el escritorio durante sesiones largas mientras el bot corre, y lo revisa varias veces por hora. Su trabajo: saber si el motor está sano, cuánto dinero simulado hay en juego y ganado/perdido, qué apuestas abiertas gestiona el bot y por qué toma o rechaza cada mercado.

## Product Purpose

Weather Bot opera en **paper/shadow** (dinero simulado; el live está bloqueado) los mercados diarios de temperatura máxima y mínima de Polymarket. Cruza observaciones meteorológicas oficiales por estación (METAR rutinario de Aviation Weather, más feeds secundarios) y un pronóstico de ensemble con los libros de órdenes, y decide si comprar el lado "Sí" o "No" de cada rango. El panel existe para leer ese trabajo de un vistazo y auditarlo. Éxito: el operador entiende en segundos el estado, el dinero y las decisiones del bot, sin abrir Telegram ni el servidor.

## Positioning

La decisión del bot es física y auditable: cada mercado está atado a una estación concreta (ICAO), a la fecha local de esa ciudad y a la regla exacta con la que liquida; el bot muestra la lectura observada, la probabilidad, el margen y los motivos reales de aceptar o rechazar. El clima y la decisión son el mismo dato, no dos módulos.

## Operating Context

- Panel web (Vite/React) servido en local; lee la API del bot (`/healthz`, `/v1/markets`, `/v1/paper/account|positions|trades|signals`). Refresco: salud 5 s, cartera 3 s, mercados 60 s.
- El bot también notifica por Telegram (entradas, ventas, pérdidas, resumen diario; comandos `/estado`, `/hoy`, `/posiciones`, `/ordenes`, `/porque`, `/diagnostico`), fuera del panel.
- Mercados en ~50 ciudades y varias zonas horarias; el "hoy" es la fecha local de cada ciudad.

## Capabilities and Constraints

- Secciones reales hoy: estado del servicio (Activo / Degradado / Iniciando / Sin conexión), modo paper/shadow, botón Actualizar, "Dinero real bloqueado"; resumen de dinero (Banca, En juego, Ganado/perdido con cerrado y abierto, Cierres ganadas/perdidas); mercados de hoy (filtro Todos/Máxima/Mínima, búsqueda por ciudad/estación/pregunta, por mercado: lectura observada, veredicto Irreversible/Observando/Sin margen/Sin señal, precio, lado, margen, estación, fuente, enlace a Polymarket); posiciones abiertas (lado SÍ/NO, ciudad, hora local, día, P&L a precio justo, arriesgó, si acierta, % listo para cobrar, hueco de liquidez, detalles técnicos); historial de cierres paginado (ganada/perdida, entrada, salida, P&L); calendario de rendimiento diario; curva de P&L con rangos.
- Señales del bot (por candidato): probabilidad del modelo, precio, margen neto, valor esperado, extremo observado y unidad, estación, permitido o no, lista de motivos (`reasons`), primera observación irreversible.
- Restricciones: sólo paper/shadow; nunca prometer ganancias ni mostrar el live como activo; no hay chat ni asistente conversacional (el bot "habla" sólo con su razonamiento real); no copiar operaciones de terceros.
- El rediseño no puede añadir ni quitar funciones.

## Brand Commitments

- Idioma español en toda la interfaz; la etiqueta paper/shadow siempre visible.
- Conservar el modo día / noche y un cielo animado de fondo (decisión del usuario, 2026-11-13).

## Evidence on Hand

- Datos reales sólo vía la API local del bot. No hay testimonios, clientes, benchmarks ni métricas públicas: no se inventan.
- Los mockups usan valores de ejemplo con forma real (ciudades, estaciones ICAO y preguntas reales de Polymarket) y deben marcarse como ilustrativos.

## Product Principles

1. El dato manda: cada número enseña su origen (estación, fuente, hora local).
2. El bot se explica: cada apuesta abierta muestra su porqué en su talón y cada mercado su veredicto; los motivos completos de rechazo viven en la API y en Telegram (`/porque`). El panel ya no tiene el registro «Lo que decide el bot» (decisión del usuario, 2026-11-17).
3. Honestidad de modo: paper/shadow y el bloqueo del dinero real nunca se esconden.
4. Lectura en segundos durante sesiones largas: estado, dinero y posiciones primero.

## Accessibility & Inclusion

Respetar `prefers-reduced-motion`; contraste legible en día y noche; objetivos táctiles ≥ 44 px.
