# Weather Trader Dashboard

Panel de simulación en React y Vite para la API local de Weather Bot.
La pestaña **Análisis** muestra primeras lecturas, tiempos de espera,
riesgo disponible y resultados por ciudad. La tabla de pérdidas explica
los motivos registrados por el motor.

## Inicio local

Arranca el [backend](../backend/docs/local.md) en el puerto 8080.
Desde `frontend/`, usa la versión de pnpm que figura en `package.json`.

```powershell
pnpm install --frozen-lockfile
pnpm exec vite --host 127.0.0.1
```

En Windows también puedes ejecutar `..\backend\scripts\run-panel.ps1`.
El [panel local](http://127.0.0.1:5174/#section-diagnostics) reenvía
`/healthz`, `/v1` y `/metrics` a la API de la misma PC.

Control muestra las pausas de AWC y el tiempo necesario para reintentar.
Análisis incluye el margen diario, el máximo por compra y los últimos rechazos
con el mínimo de orden cuando se descartaron por presupuesto. La comparación
de esperas tiene una cuenta de prueba independiente.

## Validación

```powershell
pnpm typecheck
pnpm test
pnpm build
```
