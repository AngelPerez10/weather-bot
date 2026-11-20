# Análisis de rendimiento: ¿el modelo acierta lo que dice?

Herramienta de solo lectura. Consulta la API local del bot (`GET`) y la API pública de
Gamma; no envía órdenes ni toca el motor paper. Responde tres preguntas que hoy se
decidían por intuición:

1. **Calibración.** Cuando el modelo dice 97%, ¿acierta el 97%?
2. **Dónde falla.** Por forma del rango (exacto, banda, umbral), máxima o mínima, hora
   local de la estación y estación.
3. **Qué cuesta cada filtro.** Para cada motivo de rechazo, qué hicieron las señales que
   bloqueó. Si bloquea sobre todo ganadoras, ese filtro cuesta dinero; si bloquea sobre
   todo perdedoras, se gana el puesto.

## Origen de los datos

El lanzador local registra automáticamente muestras horarias de señales del motor y
los cierres paper en `%LOCALAPPDATA%\weather-trader\paper-audit.sqlite3`. `resolve`,
`report` y `funnel` leen ese registro y el JSONL histórico. Usa `--journal ruta` antes
del subcomando si arrancaste con otro `DataDir`. `collect` sigue disponible para
servicios sin el registro local configurado.

## Uso

```powershell
cd backend
$env:PYTHONPATH = "src"

# 1. Mientras el bot corre (una vez, o repetido cada 5 min):
.venv\Scripts\python tools\analyze_performance.py collect --loop 300

# 2. Cuando haya pasado un día o más (mercados ya cerrados):
.venv\Scripts\python tools\analyze_performance.py resolve

# 3. Informe:
.venv\Scripts\python tools\analyze_performance.py report
```

`collect` guarda como máximo una fila por token cada 30 min (`--min-gap`), unos
15 MB al día. `resolve` sólo acepta un resultado final: mercado cerrado y exactamente un
desenlace ≥ 0.999 con el resto ≤ 0.001 (la misma regla del motor); lo provisional se
reintenta a las 6 h. `report --both-sides` incluye también el lado que el modelo ve
poco probable (por defecto se omite: Sí y No de un mismo rango son complementarios y
contarlos juntos dobla el mismo hecho).

## Cómo leer el informe

- **dijo / acertó / dif**: probabilidad media que declaró el modelo, frecuencia real y su
  diferencia. Negativa = sobreconfiado.
- **IC aprox.** usa la cantidad de eventos por estación, fecha y máxima o mínima para
  calcular un intervalo de Wilson aproximado. Varias observaciones del mismo evento
  comparten el desenlace y aportan menos información independiente.
- **ROI\***: ganancia por dólar arriesgado comprando al precio guardado y esperando el
  pago, con la comisión de la señal o la tarifa histórica. Es el de comprar toda
  señal del grupo, útil para comparar grupos entre sí.
- Una señal por ficha y hora (la última); el motor re-emite la misma cada ciclo.

## Límites

- El primer informe útil necesita decenas de mercados resueltos (`--min-markets`, 30 por
  defecto, avisa si faltan). Con 1–2 días la mayoría de grupos queda por debajo de `--min-n`.
- `ask_price` es el del momento de la señal; el fill real puede diferir.
- Las señales sólo cubren los mercados que el bot evaluó (no los ~1,000 vigilados).
- No sustituye al backtest histórico (`docs/backtest.md`): ése reproduce liquidaciones con
  METAR; esto mide el pronóstico propio contra el resultado.

Código: `src/weather_trader/analysis/performance.py` (funciones puras, con pruebas en
`tests/test_performance_analysis.py`) y `tools/analyze_performance.py` (CLI).


## Cobertura de países y ciudades

```powershell
.venv\Scripts\python tools\coverage_audit.py
```

Compara lo que Polymarket lista como eventos de temperatura activos (Gamma, etiqueta
`weather`) con lo que el bot descubre, y por ciudad muestra estación, mercados de hoy y la
antigüedad de la última observación. Marca las ciudades sin estación o regla soportada y las
observaciones viejas (> 3 h). Estado medido el 2026-11-16: 51 ciudades listadas, 49 con
mercados descubiertos; la única sin soporte es **Hong Kong** (66 mercados: la regla nombra el
observatorio nacional y falta el adaptador). Jinan y Zhengzhou son eventos viejos que Gamma
sigue marcando activos. El motor evalúa todos los mercados preparados (la API sólo muestra una
muestra de ~500 señales recientes, así que "ciudad sin señal visible" no significa "no evaluada").

## Embudo: qué filtros frenan las señales con margen

```powershell
.venv\Scripts\python tools\analyze_performance.py funnel --max-blockers 3
```

Sobre las señales recolectadas, lista las "casi-entradas" (lado favorito, margen neto > 0) con
pocos filtros en contra, agrupadas por qué filtro las frena. Con resultados resueltos añade
acierto y ROI: un filtro es candidato a relajarse sólo si, con decenas de casos resueltos,
acierta tanto como promete. Relajar un filtro sin esa evidencia es justo lo que este proyecto
decidió no hacer.
