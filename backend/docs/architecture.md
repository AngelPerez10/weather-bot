# Arquitectura — Weather Trader

## Alcance y límite de seguridad

La implementación inicial es la **Fase 1**: descubre mercados, conserva las reglas
íntegras, las interpreta de manera determinista y expone sólo lectura. Cada fuente
primaria queda como `primary_source_unverified` hasta que el health check de Fase 2
acredite su accesibilidad, por lo que esta fase no autoriza mercados. No incluye
wallet, firma, claves privadas, cliente de envío de órdenes ni una configuración que
permita activarlos. Cualquier ambigüedad produce `NO_TRADE`.

La fuente de resolución es autoridad para el resultado. NOAA, METAR u otros proveedores
futuros se usarán únicamente como anticipación y control de calidad; jamás reemplazan
silenciosamente la fuente indicada por las reglas.

## Componentes

```mermaid
flowchart LR
  Gamma["Gamma API pública"] --> Discovery["Discovery service"]
  Discovery --> Rules["Parser determinista"]
  Rules -->|"hash + texto original"| DB[("PostgreSQL/Timescale")]
  DB --> API["FastAPI sólo lectura"]
  API --> Dashboard["Dashboard / operador"]
  Weather["Fuentes meteorológicas"] -. "Fase 2, datos observados" .-> DB
  CLOB["CLOB WebSocket"] -. "Fase 3, libro local" .-> DB
  API --> Metrics["Prometheus"]
  Guard["ExecutionGuard"] -->|"siempre rechaza"| Block["Sin órdenes reales"]
```

## Decisiones verificadas

- Gamma (`https://gamma-api.polymarket.com`) descubre eventos y mercados públicos.
- CLOB se reserva para datos de libro y no se sondea rápidamente; se integrará por
  WebSocket en Fase 3 tras reconstrucción snapshot+deltas.
- Las órdenes CLOB requieren autenticación; esta fase no contiene secretos ni cliente
  autenticado.
- Antes de cualquier fase que pueda enviar una orden se comprobará `GET
  https://polymarket.com/api/geoblock`; un resultado bloqueado será `NO_NEW_TRADES`.
- El límite publicado para listados Gamma es amplio, pero el servicio usa paginación
  acotada e intervalos de 300 s por defecto, no polling agresivo.

Las referencias oficiales y el ejemplo real (Hong Kong / Shanghai, 7 de agosto de
2026) están documentados en `docs/operations.md`.

## Separación de responsabilidades

| Capa | Responsabilidad | No puede hacer |
| --- | --- | --- |
| `discovery` | Leer y deduplicar eventos Gamma | Decidir o ejecutar operaciones |
| `resolution_rules` | Interpretación determinista y hash | Inferir campos ausentes |
| `weather` | Contrato de observaciones con `observed_at`/`received_at` | Sustituir la fuente oficial |
| `signals` / `risk` | Fases futuras, probabilidades y límites | Firmar transacciones |
| `execution` | Límite explícito de seguridad | Enviar una orden en Fase 1 |
| `api` | Consulta de control | Mutar trading o guardar secretos |

## Evolución por fases

1. **Actual:** descubrimiento, reglas, persistencia/auditoría y API de lectura.
2. **Completada:** proveedores oficiales NOAA/Aviation Weather para METAR ICAO y
   National Weather Service para estaciones estadounidenses, con
   `observed_at`, recepción del proveedor, recepción local, METAR crudo y
   reconciliación de correcciones, retrasos y saltos físicamente improbables.
   La Fase 2 también comprueba la URL exacta de resolución contra una allowlist y
   valida que el proveedor devuelva exactamente la estación requerida. Los hosts
   sin adaptador oficial siguen en `NO_TRADE`; no existe fallback silencioso.
3. **Completada:** WebSocket CLOB público, snapshots, deltas, reconexión e invalidación
   de libros desincronizados, más métricas de profundidad, slippage e imbalance.
4. **Completada (baseline):** distribución empírica de máximas finales y señales explicables.
5. **Completada:** paper taker y maker con latencia, cola y fills parciales.
6. **Completada:** replay event-driven por `received_at` y métricas de calibración/riesgo.
7. **Completada:** propuestas shadow idempotentes `PROPOSED_NOT_SENT`.
8–9. **Bloqueadas por diseño:** requieren 500 mercados, 90 días, evidencia fuera de
   muestra, sensibilidad a latencia, revisión de seguridad y aprobación humana. El
   backend no contiene ruta de envío ni una opción para activar fondos reales.
