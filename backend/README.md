# Weather Trader backend

Servicio paper/shadow para mercados diarios de temperatura máxima y mínima de Polymarket.
Consume observaciones y libros públicos, simula maker queue, posiciones, salidas y P&L,
pero no contiene cliente autenticado, firmante, clave privada ni envío de órdenes reales.

Consulte [la arquitectura](docs/architecture.md), el [modelo de datos](docs/data-model.md)
y el [runbook](docs/operations.md). Para instalar y validar:

`GET /v1/execution/readiness` muestra la política preparada para live y las
métricas del router `dry_run`. `execution_remains_disabled` permanece verdadero:
la validación no contiene firmante ni transmite órdenes al CLOB.

```powershell
cd backend
python -m pip install -e ".[dev]"
python -m pytest -q
```
