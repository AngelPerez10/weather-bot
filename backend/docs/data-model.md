# Modelo de datos

Los registros son inmutables donde importan para la auditoría: `rule_versions` conserva
cada texto y hash; `weather_observations` conserva `observed_at` y `received_at`.
Los precios y dinero se representan como `NUMERIC`/`Decimal`, nunca `float`.

| Tabla | Clave / restricción | Propósito |
| --- | --- | --- |
| `markets` | `market_id`, `slug` único | Identidad, estado y hash de reglas vigente |
| `outcomes` | `token_id`, único `(market_id,label)` | Outcome y token CLOB |
| `resolution_specs` | un registro por mercado | Interpretación estructurada aprobada/rechazada |
| `rule_versions` | PK compuesto `(market_id,rules_hash)` | Detección de cambios de reglas |
| `weather_stations` | id de estación | Metadatos de estación |
| `weather_observations` | único estación/observado/recibido | Datos crudos, convertidos y auditables |
| `weather_provider_health` | id | Latencia, disponibilidad y errores |
| `orderbook_snapshots`, `orderbook_deltas` | id | Reconstrucción consistente del libro |
| `model_predictions`, `signals` | id | Predicciones versionadas y decisión explicable |
| `orders`, `fills`, `positions`, `resolutions` | id | Fases paper/real; idempotencia y reconciliación |
| `risk_snapshots`, `incidents` | id | Límites, interruptores e incidentes |
| `backtest_runs`, `model_versions` | id | Reproducibilidad, calibración y resultados |

La migración inicial se generará con Alembic antes del primer despliegue. Timescale
convertirá `weather_observations` y datos de libro en hypertables sólo después de que
las pruebas de carga y retención definan sus políticas.
