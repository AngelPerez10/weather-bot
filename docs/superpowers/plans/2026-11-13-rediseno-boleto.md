# Rediseño «Boleto de Pronósticos» — Plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reemplazar el aspecto del panel `frontend/` por el concepto A «Boleto de Pronósticos» sin añadir ni quitar ninguna función ni dato.

**Architecture:** Mismo árbol React/Vite/Tailwind 4 y mismo `useBotState` (no se toca la capa de datos). Se cambian tokens (`index.css`), fuentes (`index.html`) y la presentación de cada componente; se añade un módulo puro `lib/reasons.ts` que traduce datos que la API ya entrega (`PaperSignal.reasons`, `model_probability`, `net_edge`, `allowed`) a etiquetas en español, y un componente nuevo `BotDecisions` que los muestra.

**Tech Stack:** React 19, Vite 6, Tailwind 4 (`@theme`), TypeScript 5, lucide-react; Vitest (dev) sólo para `lib/reasons.ts`.

**Spec:** contrato de dirección en `.impeccable/surfaces/frontend-src-app-tsx.md`; mockup de referencia `.impeccable/mocks/weather-ai-redesign/a-boleto/index.html` con capturas `desktop.png`, `desktop-noche.png`, `mobile.png`; verdad de producto en `PRODUCT.md`.

## Global Constraints

- Todo texto en español. «Paper / shadow» y «Dinero real bloqueado» visibles en todo momento (sello del folio + barra superior en móvil).
- Ninguna función nueva ni quitada: Actualizar, día/noche, filtro Todos/Máxima/Mínima, búsqueda, enlaces a Polymarket, «Detalles técnicos», hueco de liquidez, paginación de cierres, calendario, curva con rangos 7 d / 30 d / Todo, estados cargando/vacío/error.
- Sin chat ni asistente; el bot sólo «habla» con campos reales de `PaperSignal`. Ningún texto narrativo inventado.
- No tocar `src/hooks/useBotState.ts`, `src/lib/api.ts`, `src/lib/types.ts` ni el backend.
- Tokens exactos (día): `--t0 #f7fbf8 --t1 #eaf4ee --t2 #dcece2 --t3 #c3dccd --t4 #8fb8a2 --t5 #4f8a72 --t6 #1e5c48 --t7 #173f33 --t8 #1d2b27 --rose #f5e3e6 --serial #a52b23 --serial-soft #f1d4d1`; ganancia = `--t6`, pérdida = `--serial`.
- Tokens exactos (noche, clase `.dark` en `<html>`): `--t0 #0c1a16 --t1 #10221c --t2 #163029 --t3 #21443a --t4 #2f6052 --t5 #5f9e86 --t6 #8fd3b4 --t7 #c3e8d6 --t8 #e3efe8 --rose #3a1f22 --serial #f08a7e --serial-soft #4a2421`; ganancia `#8fd3b4`, pérdida `#f08a7e` (declararlas literalmente en el bloque `.dark`, no vía `var()` heredado: ese fue el bug del mockup).
- Fuentes: Sofia Sans Extra Condensed 500–800 (títulos y etiquetas en mayúsculas), Sofia Sans 400–600 (texto), JetBrains Mono 400–600 (toda cifra, `tabular-nums`).
- Movimiento (better-ui): presión `scale .96` en 150 ms ease-out sólo `:not(:disabled)`; estados interactivos con `transition` (nunca keyframes) nombrando propiedades (nunca `all`); entradas del feed: opacidad + blur 4 px + translateY 12 px, 300 ms ease-out, escalonado 100 ms, sólo bajo `prefers-reduced-motion: no-preference`; con `reduce`, sólo fundido de opacidad. Hover sólo dentro de `@media (hover:hover)`.
- Cambio de tema sin «barrido»: desactivar transiciones durante el cambio de clase (receta better-ui).
- Prohibidos: eyebrow/kicker encima de títulos, números de sección 01/02/03, bordes de color >1 px a un lado, sombras duras sin desenfoque, texto con degradado.
- Contraste AA en día y noche (el hook de impeccable lo revisa).

## Review Focus

- La API no responde con datos ya cargados → el aviso de error aparece sin borrar banca/posiciones previas y el sello paper sigue visible.
- `signals` vacío o sin coincidencia para una posición → el talón muestra «Sin señal evaluada», nunca un porqué inventado.
- Códigos de motivo que el mapa no conoce (el motor tiene >50) → se muestran legibles (`snake_case` → «snake case»), nunca vacíos.
- Nombres/preguntas largas (Ciudad de México, preguntas de 90+ caracteres) a 390 px → truncado con `title`, sin scroll horizontal de página.
- Cambio día/noche repetido y `prefers-reduced-motion: reduce` → sin animaciones de desplazamiento ni barrido de colores.

---

### Task 1: Lógica pura de razonamiento del bot

**Files:**
- Create: `frontend/src/lib/reasons.ts`
- Test: `frontend/src/lib/reasons.test.ts`
- Modify: `frontend/package.json` (devDependency `vitest`, script `"test": "vitest run"`)

**Interfaces:**
- Produces:
  - `reasonLabel(code: string): string`
  - `topReasons(signals: PaperSignal[], limit: number): { code: string; label: string; count: number }[]` — cuenta sólo señales con `allowed === false`, orden descendente por `count`, empate por `code`.
  - `botVerdict(signal: PaperSignal): "entra" | "observa" | "rechaza"` — `allowed` → `entra`; si no y `Number(net_edge) > 0` → `observa`; si no → `rechaza`.
  - `confidenceStep(probability: number | string): 1 | 2 | 3 | 4 | 5` — límites `< 0.80 → 1`, `< 0.90 → 2`, `< 0.95 → 3`, `< 0.99 → 4`, resto `5`.
  - `signalForMarket(signals: PaperSignal[], marketId: string, outcome?: "Yes" | "No"): PaperSignal | undefined` — prefiere el `outcome` pedido; si no se pide, prefiere `"No"` (misma regla que hoy usan `WeatherMarketsPanel`/`PositionsPanel`).

- [ ] **Step 1: Write the failing tests** (`reasons.test.ts`)

```ts
expect(reasonLabel("ensemble_forecast_unavailable")).toBe("Sin pronóstico de ensemble");
expect(reasonLabel("net_edge_below_threshold")).toBe("Margen neto bajo el mínimo");
expect(reasonLabel("monotonic_confirmation_required")).toBe("Falta confirmación física");
expect(reasonLabel("entry_has_no_net_round_trip_profit")).toBe("Sin ganancia tras comisiones");
expect(reasonLabel("spread_too_wide")).toBe("Spread demasiado ancho");
expect(reasonLabel("weather_data_stale")).toBe("Dato meteorológico viejo");
expect(reasonLabel("some_new_code")).toBe("some new code");            // fallback
expect(confidenceStep(0.999)).toBe(5); expect(confidenceStep("0.94")).toBe(3); expect(confidenceStep(0.5)).toBe(1);
expect(botVerdict(sig({ allowed: true }))).toBe("entra");
expect(botVerdict(sig({ allowed: false, net_edge: "0.052" }))).toBe("observa");
expect(botVerdict(sig({ allowed: false, net_edge: "-0.0035" }))).toBe("rechaza");
expect(topReasons([sig({allowed:false,reasons:["a","b"]}), sig({allowed:false,reasons:["a"]}), sig({allowed:true,reasons:["a"]})], 5))
  .toEqual([{ code: "a", label: "a", count: 2 }, { code: "b", label: "b", count: 1 }]);
expect(signalForMarket([sig({market_id:"1",outcome:"Yes"}), sig({market_id:"1",outcome:"No"})], "1")?.outcome).toBe("No");
expect(signalForMarket([], "1")).toBeUndefined();
```
(`sig(partial)` es un helper del test que completa un `PaperSignal` válido.)

- [ ] **Step 2: Run** `corepack pnpm exec vitest run src/lib/reasons.test.ts` — Expected: FAIL (módulo no existe).

- [ ] **Step 3: Implement `reasons.ts`.** El mapa cubre al menos estos códigos del motor, con estas etiquetas exactas:
`ensemble_forecast_unavailable` Sin pronóstico de ensemble · `ensemble_forecast_stale` Pronóstico de ensemble viejo · `ensemble_probability_below_threshold` Probabilidad del ensemble bajo el mínimo · `model_probability_below_threshold` Probabilidad bajo el mínimo · `net_edge_below_threshold` Margen neto bajo el mínimo · `non_positive_expected_value` Valor esperado no positivo · `entry_has_no_net_round_trip_profit` Sin ganancia tras comisiones · `monotonic_confirmation_required` Falta confirmación física · `high_confidence_confirmation_required` Falta confirmación de alta confianza · `intraday_probability_not_monotonic_confirmation` Probabilidad intradía sin sello físico · `value_entry_requires_monotonic_confirmation` Entrada de valor sin sello físico · `primary_source_confirmation_unavailable` Sin confirmación de la fuente oficial · `primary_source_confirmation_stale` Confirmación oficial vieja · `primary_secondary_temperature_disagreement` Fuentes en desacuerdo · `spread_too_wide` Spread demasiado ancho · `maker_bid_too_far_behind_best_bid` Puja detrás de la mejor · `orderbook_unavailable` Sin libro de órdenes · `entry_book_stale` Libro viejo · `weather_data_stale` Dato meteorológico viejo · `exact_bucket_extreme_window_not_open` Aún no es hora para rango exacto · `ensemble_local_entry_window_not_open` Aún no es hora local de entrada · `target_date_not_today` No es el día del mercado · `market_closed` Mercado cerrado · `station_quarantined_pending_calibration` Estación en cuarentena · `market_stream_disconnected` Flujo de mercado desconectado. Fallback: `code.replaceAll("_", " ")`.

- [ ] **Step 4: Run** `corepack pnpm exec vitest run` — Expected: PASS.

- [ ] **Step 5: Commit** `feat(frontend): bot reasoning labels and verdicts from real signal fields`

---

### Task 2: Mundo visual — tokens, fuentes, cielo y tema

**Files:**
- Modify: `frontend/index.html` (fuentes), `frontend/src/index.css` (todo `@theme` y keyframes), `frontend/src/hooks/useTheme.ts`, `frontend/src/components/SkyBackdrop.tsx`

**Interfaces:**
- Produces: utilidades Tailwind `bg-t0…t8`, `text-t0…t8`, `text-serial`, `bg-rose`, `bg-serial-soft`; familias `font-display` (Sofia Sans Extra Condensed), `font-sans` (Sofia Sans), `font-mono` (JetBrains Mono); keyframes `drift`, `twinkle`, `pulse-live`, `enter`, `fade`, `shimmer`; `<SkyBackdrop theme>` = franja de 200 px (160 px < 720 px) con sol + 3 nubes de día, luna + estrellas de noche.

- [ ] **Step 1:** Reemplazar los tokens actuales por los de *Global Constraints* (día en `@theme`, noche en `.dark`), con `--sky1/2/3` día `#cfe6f7 #9ec9e8 #7eb0d6`, noche `#060914 #0e1628 #15233a`. Borrar keyframes que ya no se usan (`aurora`, `float-y`, `spark-draw`, `goal-burst`, `icon-pop`, `live-ping`, `bar-up`).
- [ ] **Step 2:** `useTheme.toggle` aplica la supresión de transiciones: añade un `<style>* { transition: none !important }</style>`, cambia la clase, fuerza reflow con `getComputedStyle(document.body).opacity` y retira el estilo en el siguiente `requestAnimationFrame`.
- [ ] **Step 3:** `SkyBackdrop` como en el mockup (`.sky` y sus hijos), `aria-hidden`, animaciones sólo bajo `motion-safe`. Deja de ser `position: fixed`: es una franja en flujo debajo de la barra superior.
- [ ] **Step 4: Verify** `corepack pnpm typecheck && corepack pnpm build` — Expected: ambos sin errores.
- [ ] **Step 5: Commit** `feat(frontend): boleto world tokens, fonts, sky band and smear-free theme switch`

---

### Task 3: Barra superior + cabecera‑boleto de dinero

**Files:**
- Modify: `frontend/src/components/StationHeader.tsx` (pasa a ser la barra superior), `frontend/src/components/PnlStrip.tsx` (pasa a ser la cabecera-boleto), `frontend/src/App.tsx` (sólo el cableado: pasar las props nuevas y quitar `<BotControls>`)
- Delete: `frontend/src/components/BotControls.tsx` (Actualizar, estado y «Dinero real bloqueado» pasan a la barra y al sello; nada se pierde)

**Interfaces:**
- Consumes: Task 2 tokens.
- Produces: `StationHeader({ health, offline, theme, onToggleTheme, loading, updatedAt, onRefresh })` — añade a las props actuales las de `BotControls`. `PnlStrip({ account, positions, health })`.

- [ ] **Step 1:** `StationHeader`: barra pegajosa de 60 px (56 px móvil) con marca «WEATHER·BOT» (punto en `--serial`), pestañas Control/Mercados/Historial (anclas existentes), estado (Activo/Degradado/Iniciando/Sin conexión con la misma lógica de hoy) + «Último ciclo HH:MM:SS» de `health.discovery.paper_last_cycle_at`, reloj, botón Día/noche y botón primario **Actualizar** (spinner cuando `loading`). En < 720 px: ocultar pestañas y reloj; aparece barra inferior fija con las 3 anclas.
- [ ] **Step 2:** `PnlStrip`: tarjeta montada −120 px sobre el cielo, guilloché SVG de fondo (el `<pattern>` del mockup, trazos con `--t2` y `--rose`), 4 celdas con las cifras y textos de hoy (Banca, En juego, Ganado/perdido con «Cerrado · abierto», Cierres ganadas/perdidas) y una quinta celda «folio»: sello rotado −4° «Muestra sin valor / Paper / shadow · dinero real bloqueado» en `--serial` + «Serie AAAA·MM·DD — Nº NNNNNN» (`NNNNNN` = `account.wins + account.losses + account.open_positions`, con ceros a 6). Conservar `useCountUp` y `fairUnrealized` tal cual. Si `health?.execution !== "paper"`, el sello dice «Solo lectura» (misma regla que hoy en `BotControls`).
- [ ] **Step 3: Verify** typecheck + build; abrir `vite` con el túnel/API local y comparar la franja superior con `a-boleto/primer-viewport.png` a 1440 px.
- [ ] **Step 4: Commit** `feat(frontend): top bar and slip header with paper/shadow stamp`

---

### Task 4: Apuestas abiertas como boletos con talón

**Files:**
- Modify: `frontend/src/components/PositionsPanel.tsx`

**Interfaces:**
- Consumes: `signalForMarket`, `confidenceStep` (Task 1).
- Produces: sin cambio de props.

- [ ] **Step 1:** Cada posición = `article.slip` de dos columnas (`1fr 210px`; una columna < 720 px con la perforación en horizontal). Cuerpo: chip SÍ/NO, ciudad en display, hora local + día, P&L a precio justo (misma fórmula de hoy), pregunta enlazada a Polymarket truncada, «Arriesgó / Si acierta», barra «N% listo», aviso de hueco de liquidez y «Detalles técnicos» con exactamente los mismos campos de hoy.
- [ ] **Step 2:** Talón (`aside.stub`) separado por perforación de puntos a 1 px: «Por qué entró» = `Lectura {observed_extreme}{observed_unit} en {station_id}` + punto de confianza de diámetro `4/6/8/10/12 px` según `confidenceStep(model_probability)` con «Confianza NN.N%» + «Margen +N.N¢» si `net_edge > 0`; folio «Nº {market_id}» en mono `--serial`. Sin señal → «Sin señal evaluada» y sin punto.
- [ ] **Step 3: Verify** typecheck + build + captura 390 px sin scroll horizontal (caso Review Focus de nombres largos).
- [ ] **Step 4: Commit** `feat(frontend): open bets as perforated slips with the bot's real reasons`

---

### Task 5: «Lo que decide el bot»

**Files:**
- Create: `frontend/src/components/BotDecisions.tsx`

**Interfaces:**
- Consumes: `botVerdict`, `reasonLabel`, `topReasons` (Task 1).
- Produces: `BotDecisions({ signals }: { signals: PaperSignal[] })`.

- [ ] **Step 1:** Lista de las 6 señales más recientes por `generated_at`: insignia Entra/Observa/Rechaza (`--t3`/contorno `--t4`/`--serial-soft`), «Ciudad · máxima|mínima N° · SÍ|NO» (tipo y grado leídos de `title` con la misma regex que `WeatherMarketsPanel.contractDegree/laneOf`), motivo = primeros 2 `reasonLabel(reasons)` unidos por « · », y a la derecha `p NN.N%` y precio en ¢. Entra con la animación `enter` escalonada 100 ms (sólo `motion-safe`); al llegar una señal nueva sólo anima esa fila (clave = `signal_id`).
- [ ] **Step 2:** Debajo, `topReasons(signals, 4)` como píldoras «Etiqueta N». Vacío → «Aún no hay señales evaluadas.»
- [ ] **Step 3: Verify** typecheck + build.
- [ ] **Step 4: Commit** `feat(frontend): bot decisions feed from real signal reasons`

---

### Task 6: Mercados, historial, calendario, curva y composición

**Files:**
- Modify: `frontend/src/components/WeatherMarketsPanel.tsx`, `ClosedTradesTable.tsx`, `PerformanceCalendar.tsx`, `PnlChart.tsx`, `frontend/src/App.tsx`
- Delete: `frontend/src/components/SectionHeading.tsx` (sus números 01/02/03 son un patrón prohibido) y `IconBadge.tsx` si queda sin uso

**Interfaces:**
- Consumes: `signalForMarket` (sustituye los `useMemo` duplicados de «una señal por mercado»).

- [ ] **Step 1:** `WeatherMarketsPanel`: mismo filtrado, orden, tope de 80 y Gamma; nuevo aspecto: lectura en mono a la izquierda, ciudad + chip Irreversible/Observando/Sin margen/Sin señal (`--t3`, contorno `--t4`, `--t1`), subtítulo «Máxima|Mínima N° · ICAO · host», precio en ¢ con lado y margen. Segmentado y búsqueda como en el mockup.
- [ ] **Step 2:** `ClosedTradesTable` titulado «Talones cobrados», con la marca de talón rasgado (`clip-path` del mockup) en Ganada y `--serial` en Perdida; misma paginación de 10. `PerformanceCalendar` y `PnlChart` con la rampa (`--t1` vacío, `--t3`/`--t4` ganancia, `--serial-soft` pérdida; texto `--t7/--t8` sobre `--t3/--t4` por contraste).
- [ ] **Step 3:** `App.tsx`: barra → cielo → cabecera-boleto → nota «Datos de ejemplo…» **no** (eso era sólo del mockup) → rejilla `1.25fr 1fr` (izquierda Apuestas abiertas + Lo que decide el bot; derecha Mercados) → Talones cobrados → calendario + curva → pie actual. Error de API: aviso `--rose` debajo de la cabecera, conservando los datos previos.
- [ ] **Step 4: Verify** `corepack pnpm typecheck && corepack pnpm build && corepack pnpm exec vitest run` — Expected: todo verde.
- [ ] **Step 5: Commit** `feat(frontend): markets, history and layout in the boleto world`

---

### Task 7: Verificación visual y cierre

- [ ] **Step 1:** Con el bot local corriendo (`backend/scripts/run-local.ps1`) y `corepack pnpm exec vite --host 127.0.0.1`, capturar 1440 día, 1440 noche y 390 a `.impeccable/review/desktop.png`, `desktop-noche.png`, `mobile.png` (Chrome headless; el móvil dentro de un iframe de 390 px, igual que se hizo con los mockups).
- [ ] **Step 2:** Revisar contra el mockup A y los 5 puntos de *Review Focus*; correr `impeccable detect --json` sobre `frontend/src` y corregir lo mecánico.
- [ ] **Step 3:** Revisión final independiente (impeccable-finish-reviewer) con el contrato de dirección, el mockup como referencia y las capturas; después, actualizar `DESIGN.md` (impeccable-documenter) porque el mundo visual cambió.
- [ ] **Step 4: Commit** `docs(design): record the boleto world in DESIGN.md`
