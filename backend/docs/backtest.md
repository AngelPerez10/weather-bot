# Backtest de mercados de temperatura (reglas METAR, nov-2026)

Desde ~1-nov-2026 los mercados diarios de máxima/mínima liquidan con los METAR
**rutinarios** de aviationweather.gov: vale el grupo `T` (décimas de °C); sin él,
la temperatura entera del cuerpo; los SPECI no cuentan; °F = °C×9/5+32 y se
redondea al entero más cercano con el .5 hacia arriba (`-8.5 → -8`). La regla
está en `src/weather_trader/backtesting/metar_settlement.py` con pruebas tomadas
de los ejemplos del propio texto del mercado.

## Uso

```powershell
cd backend
$env:PYTHONPATH = "src"
.venv\Scripts\python tools\backtest_weather.py download --start 2026-10-20 --end 2026-11-12
.venv\Scripts\python tools\backtest_weather.py run
```

La caché vive fuera del repo (`%LOCALAPPDATA%\weather-trader\backtest-cache\`) y
la descarga se reanuda donde quedó. `run` escribe `results.csv` con la rejilla
completa.

## Qué mide

1. **Reproducción de la liquidación**: para cada evento reconstruye el extremo
   del día con los METAR y comprueba que cae en el bin que Polymarket pagó. Un
   evento que no se reproduce se excluye de todo cálculo de P&L.
2. **Sellado** (`seal`): el primer METAR que hizo cierto el resultado (bin ya
   superado → No seguro; bin abierto ya alcanzado → Sí seguro; o fin del día).
   Se compra el lado seguro con prints reales posteriores a `sello + L`, para
   latencias L de 30 a 600 s, contra topes de precio 0.95–0.99.
3. **Casi seguro** (`near`): sin pronóstico; tras la hora local H, No en bins a
   ≥D grados de distancia del extremo actual. Riesgo real, se mide su acierto.

## Modelo de fills (limitaciones)

- `/v2/trades` con `taker_only=true`: una fila por fill. **BUY** en nuestro token
  = alguien tomó un ask (liquidez para un taker); **SELL** = alguien vendió contra
  una puja (liquidez para un maker que ya estuviera puesto).
- Los prints no son un libro: cada fill está acotado a `tamaño × captura`
  (1, 0.5, 0.25) y al presupuesto por mercado. La comisión taker se estima con
  el coeficiente histórico de clima vigente en la fecha de cada fill.
- `near` sólo compra en los 15 min siguientes a la señal: los prints posteriores
  existen en parte *porque* el resultado se aclaró, y usarlos filtra el futuro
  (en la prueba de 2 días inflaba el resultado de ~$30/día a ~$650/día).
- `near` se ordena con la 1a mitad de los días y se reporta la 2a mitad aparte,
  para no confundir el mejor de 90 combos con una estrategia real.
- La hora de publicación histórica de cada METAR no existe; L se mide desde la
  hora de observación. Con fuentes NOAA el bot medía ~222 s de mediana.

Investigación únicamente: no envía órdenes ni copia operaciones de nadie.
