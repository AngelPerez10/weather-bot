---
name: Weather Bot
description: Talonario de apuestas meteorológicas paper/shadow con el porqué del bot impreso en cada talón.
colors:
  t0: "#f7fbf8"
  t1: "#eaf4ee"
  t2: "#dcece2"
  t3: "#c3dccd"
  t4: "#8fb8a2"
  t5: "#4f8a72"
  t6: "#1e5c48"
  t7: "#173f33"
  t8: "#1d2b27"
  serial: "#a52b23"
  serial-soft: "#f1d4d1"
  rose: "#f5e3e6"
  ground: "#f7fbf8"
  panel: "#ffffff"
  ink: "#1d2b27"
  muted: "#4c625a"
  rule: "#c3dccd"
  rule-soft: "#dcece2"
  win: "#1e5c48"
  loss: "#a52b23"
  sky1: "#cfe6f7"
  sky2: "#9ec9e8"
  sky3: "#7eb0d6"
typography:
  display:
    fontFamily: "Sofia Sans Extra Condensed, system-ui, sans-serif"
    fontSize: "24px"
    fontWeight: 700
    lineHeight: 1.15
    letterSpacing: "0em"
  headline:
    fontFamily: "Sofia Sans Extra Condensed, system-ui, sans-serif"
    fontSize: "22px"
    fontWeight: 700
    lineHeight: 1.15
    letterSpacing: "0.02em"
  title:
    fontFamily: "Sofia Sans Extra Condensed, system-ui, sans-serif"
    fontSize: "17px"
    fontWeight: 700
    letterSpacing: "0.05em"
  body:
    fontFamily: "Sofia Sans, system-ui, sans-serif"
    fontSize: "clamp(0.875rem, 0.82rem + 0.28vw, 1.0625rem)"
    fontWeight: 400
    lineHeight: 1.5
  label:
    fontFamily: "Sofia Sans Extra Condensed, system-ui, sans-serif"
    fontSize: "13px"
    fontWeight: 700
    letterSpacing: "0.08em"
  figure-lg:
    fontFamily: "JetBrains Mono, ui-monospace, monospace"
    fontSize: "34px"
    fontWeight: 500
    lineHeight: 1
    letterSpacing: "-0.02em"
    fontFeature: "tnum"
  figure:
    fontFamily: "JetBrains Mono, ui-monospace, monospace"
    fontSize: "13px"
    fontWeight: 500
    fontFeature: "tnum"
rounded:
  chip: "4px"
  control: "6px"
  field: "8px"
  slip: "10px"
  panel: "12px"
  pill: "14px"
spacing:
  gutter-mobile: "16px"
  panel-x: "22px"
  shell-x: "32px"
  grid-gap: "24px"
  slip-gap: "14px"
components:
  button:
    backgroundColor: "{colors.t0}"
    textColor: "{colors.t8}"
    rounded: "{rounded.field}"
    padding: "0 14px"
    height: "44px"
  button-hover:
    backgroundColor: "{colors.t2}"
  button-primary:
    backgroundColor: "{colors.t6}"
    textColor: "{colors.t0}"
    rounded: "{rounded.field}"
    padding: "0 14px"
    height: "44px"
  button-primary-hover:
    backgroundColor: "{colors.t7}"
  nav-link:
    textColor: "{colors.t6}"
    typography: "{typography.title}"
    rounded: "{rounded.control}"
    padding: "0 12px"
    height: "44px"
  nav-link-active:
    backgroundColor: "{colors.t1}"
    textColor: "{colors.t8}"
  segment:
    backgroundColor: "{colors.t1}"
    rounded: "{rounded.field}"
    padding: "3px"
  segment-option-active:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.t8}"
    rounded: "{rounded.control}"
    height: "44px"
  search-field:
    backgroundColor: "{colors.t0}"
    textColor: "{colors.t8}"
    rounded: "{rounded.field}"
    padding: "0 12px"
    height: "44px"
  panel:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.t8}"
    rounded: "{rounded.panel}"
  slip:
    backgroundColor: "{colors.t1}"
    rounded: "{rounded.slip}"
    padding: "14px 16px"
  slip-stub:
    backgroundColor: "{colors.t2}"
    padding: "14px 16px 14px 20px"
    width: "210px"
  verdict-entra:
    backgroundColor: "{colors.t3}"
    textColor: "{colors.t7}"
    rounded: "{rounded.chip}"
    height: "24px"
  verdict-observa:
    backgroundColor: "{colors.t1}"
    textColor: "{colors.t6}"
    rounded: "{rounded.chip}"
    height: "24px"
  verdict-rechaza:
    backgroundColor: "{colors.serial-soft}"
    textColor: "{colors.serial}"
    rounded: "{rounded.chip}"
    height: "24px"
  side-no:
    backgroundColor: "{colors.serial-soft}"
    textColor: "{colors.serial}"
    rounded: "{rounded.chip}"
    height: "22px"
  side-si:
    backgroundColor: "{colors.t3}"
    textColor: "{colors.t7}"
    rounded: "{rounded.chip}"
    height: "22px"
  tally-pill:
    backgroundColor: "{colors.t1}"
    rounded: "{rounded.pill}"
    padding: "4px 10px"
  stamp:
    textColor: "{colors.serial}"
    rounded: "{rounded.control}"
    padding: "6px 10px"
---

# Design System: Weather Bot

## Overview

**Creative North Star: "El Talonario de Pronósticos"**

El panel es un talonario de boletos de quiniela impreso en tinta de seguridad. Cada apuesta paper es un boleto foliado con talón perforado, y en el talón va impreso el porqué del bot. La cabecera de dinero es la cabecera del boleto: fondo guilloché, cifras en tipografía mono tabular, y un sello rojo girado que dice "Muestra sin valor" porque el modo es paper/shadow y el dinero real está bloqueado. Todo el papel sale de una sola rampa verde de nueve tintas; el único color ajeno a ella es el rojo de folio, reservado para el número de serie, el sello, el lado "NO" y lo que pierde.

Sobre el papel, una franja de cielo animado de 200 px a todo ancho cumple el compromiso día/noche de la marca: de día, degradado azul con tres nubes que derivan y un sol; de noche, el mismo cielo en azul tinta con estrellas que titilan y una luna en creciente. La cabecera-boleto se monta 120 px sobre esa franja, de modo que el cielo asoma por arriba y el talonario empieza encima de él. La densidad es de escritorio de operador: paneles blancos con bordes de 1 px, renglones apretados, cifras siempre alineadas.

La noche no es un tema oscuro genérico: es la misma rampa invertida sobre verde tinta (`#0c1a16`), con el rojo de folio aclarado a coral para conservar contraste.

**Key Characteristics:**
- Una rampa tonal única de 9 pasos (`t0`–`t8`) para fondo, papel, reglas, chips, texto y acento.
- Rojo de folio (`serial`) como única tinta de contraste: serie, sello, "NO", pérdidas.
- Sofia Sans Extra Condensed en mayúsculas para títulos y etiquetas; Sofia Sans para texto; JetBrains Mono tabular para toda cifra.
- Boletos con talón separado por perforación de puntos a 1 px.
- Cielo animado día/noche a todo ancho bajo la cabecera de dinero.
- Movimiento sólo con `motion-safe`, entradas de 300 ms con desenfoque y subida.

## Colors

Tinta de seguridad verde menta a verde billete, más un rojo de folio y un rosa de seguridad. Día y noche comparten nombres de token; los valores de noche viven literalmente bajo `.dark`.

### Primary
- **Verde Billete** (`t6`): el acento operativo. Botón primario "Actualizar", enlaces de navegación, foco (`outline` de 2 px), barra de progreso de salida, puntos de confianza, texto de etiqueta de la cabecera, `win`. En noche pasa a menta clara (`#8fd3b4`).
- **Verde Tinta Profundo** (`t7`): hover del primario y texto sobre chips claros (`ENTRA`, `SÍ`).

### Secondary
- **Rojo de Folio** (`serial`): número de serie y folio, sello "Muestra sin valor", punto de estado cuando el motor no está vivo, separador de la marca, aviso móvil "Dinero real bloqueado", veredicto `RECHAZA`, lado `NO`, pérdidas (`loss`). En noche, coral (`#f08a7e`).
- **Rojo de Folio Suave** (`serial-soft`): fondo de los chips `RECHAZA` y `NO`. Noche `#4a2421`.

### Tertiary
- **Rosa de Seguridad** (`rose`): fondo de avisos (`boleto-api-error`, pista de fase, "bolsillo" del boleto) y la mitad cálida del guilloché. Noche `#3a1f22`.
- **Cielo** (`sky1`→`sky3`): sólo para la franja de cielo. Noche `#060914`, `#0e1628`, `#15233a`. El sol es `#ffe9a8`; luna y estrellas `#eef4ff`.

### Neutral
- **Papel Menta** (`t0` / `ground`): fondo de página, barra superior, campos y botones secundarios.
- **Papel Blanco** (`panel`): superficie de todos los paneles. Noche `#11241e`.
- **Menta Lavada** (`t1`): cuerpo del boleto, cabecera de tablas, segmentado, hover de renglón, píldoras de conteo.
- **Menta Talón** (`t2`): talón del boleto, divisiones de la cabecera de dinero, hover de controles.
- **Regla Menta** (`t3` / `rule`): reglas de 1 px, bordes de botón, chip `ENTRA`/`SÍ`. `rule-soft` (`t2`) para divisiones internas de listas.
- **Salvia** (`t4`): puntos de la perforación, contorno del chip `OBSERVANDO`, barra de desplazamiento.
- **Musgo** (`t5`): reservado en la rampa; sin uso directo en componentes.
- **Tinta** (`t8` / `ink`): texto principal. **Tinta Gris** (`muted`): metadatos, etiquetas, motivos.

### Named Rules
**The One Ramp Rule.** Todo el papel, regla, chip y texto sale de `t0`–`t8`. Un color nuevo para un estado nuevo es un error: busca su paso en la rampa.

**The Folio Red Rule.** `serial` sólo marca serie/folio, el sello y el aviso de modo paper, el punto de la marca, el motor no vivo, el "NO", el rechazo y la pérdida. Nunca decora ni sirve de segundo acento.

**The Paired Theme Rule.** Todo token se redefine bajo `.dark`; ningún componente escribe un color literal que no tenga su par nocturno (excepción: sol, luna y estrellas del cielo, que sólo existen en un tema).

## Typography

**Display Font:** Sofia Sans Extra Condensed (con system-ui)
**Body Font:** Sofia Sans (con system-ui)
**Label/Mono Font:** JetBrains Mono (con ui-monospace) para cifras; las etiquetas usan la condensada.

**Character:** Condensada en mayúsculas como los encabezados impresos de un boleto de Pronósticos; sans humanista legible para el texto; mono tabular como la numeración de una máquina foliadora.

### Hierarchy
- **Display** (700, 24px, 1.15, mayúsculas): títulos de panel ("APUESTAS ABIERTAS", "LO QUE DECIDE EL BOT") y la marca (800, 24px).
- **Headline** (700, 22px, mayúsculas, +0.02em): ciudad en el boleto.
- **Title** (700, 17px, mayúsculas, +0.05em): pestañas de navegación.
- **Body** (400, clamp 14→17px, 1.5): texto corrido y renglones. Metadatos a 13px en `muted`.
- **Label** (700, 13px, mayúsculas, +0.08em): etiquetas de talón, cabeceras de tabla (14px), `summary`. Etiquetas de la cabecera de dinero a 15px en `t6`.
- **Cifra grande** (JetBrains Mono 500, 34px → 26px en móvil, −0.02em, tabular): Banca, En juego, Ganado/perdido, Cierres.
- **Cifra** (JetBrains Mono 400–500, 12–18px, tabular): precios, probabilidades, P&L del boleto (18px), folio, reloj, calendario.

### Named Rules
**The Tabular Rule.** Toda cifra (dinero, precio, probabilidad, hora, folio) va en JetBrains Mono con `tabular-nums`; el `body` ya hereda `tabular-nums`.

**The One Condensed Rule.** Títulos, etiquetas, chips, veredictos y sello usan sólo la familia condensada, siempre en mayúsculas. No hay una segunda familia display.

## Layout

Contenedor central `max-width: 1440px` con 32px de margen lateral (16px bajo 720px). Barra superior pegajosa de 60px (56px en móvil). Franja de cielo de 200px (160px en móvil) en flujo; el contenedor se monta con `margin-top: -120px` sobre ella. Debajo de la cabecera de dinero, rejilla `1.25fr / 1fr` (apuestas abiertas + decisiones a la izquierda, mercados a la derecha) con 24px de separación; abajo, talones cobrados a todo ancho y un dúo `0.9fr / 1.3fr` (calendario + curva). Bajo 1180px todo colapsa a una columna y la cabecera de dinero pasa a 2×2 con el folio a lo ancho.

Relleno interno de panel: 18px 22px en encabezados y 22px laterales en listas (16px en móvil). Separación entre boletos 14px. Bajo 720px las pestañas se mueven a una barra inferior fija de 58px que respeta `safe-area-inset-bottom`, y una línea roja bajo la barra superior mantiene visible "Paper / shadow · Dinero real bloqueado". Objetivos táctiles mínimos de 44px en botones, pestañas, segmentos, campos, días del calendario y `summary`.

## Elevation & Depth

Plano con capas tonales: los paneles son papel blanco sobre papel menta, separados por color, no por sombra. Hay sólo tres sombras, todas suaves y con tinte verde tinta, nunca de offset duro.

### Shadow Vocabulary
- **Cabecera de boleto** (`box-shadow: 0 1px 2px rgb(18 40 32 / .08), 0 12px 32px -12px rgb(18 40 32 / .25)`): sólo la cabecera de dinero, que flota sobre el cielo.
- **Boleto en hover** (`box-shadow: 0 6px 18px -10px rgb(18 40 32 / .4)`): un boleto abierto bajo el puntero (sólo `hover: hover`).
- **Segmento activo** (`box-shadow: 0 1px 2px rgb(18 40 32 / .12)`): la opción elegida del segmentado.

### Named Rules
**The Paper-On-Paper Rule.** La profundidad es tonal. Una sombra nueva sólo es válida si es una respuesta a estado o la cabecera sobre el cielo.

## Shapes

Esquinas suavemente redondeadas en escala corta: 4px para chips, veredictos y lado; 6px para pestañas, opciones y días; 8px para botones, campos y segmentado; 10px para el boleto; 12px para paneles y la cabecera; 14px sólo para píldoras de conteo. Todas las reglas y perforaciones miden 1px. La perforación del talón es una columna de puntos (`radial-gradient` de 1px cada 7px en `t4`); en móvil el talón pasa debajo y la perforación se vuelve horizontal. El sello está girado −4° con borde de 2px. El renglón de historial lleva una muesca de papel rasgado (`clip-path`) como marca de talón cobrado.

## Components

### Buttons
Táctiles y discretos, como botones de una máquina de caja.
- **Shape:** esquinas de 8px, alto mínimo 44px, borde de 1px `t3`.
- **Secundario:** papel `t0`, texto `t8`, 14px/600, icono Lucide de 16px; hover `t2`.
- **Primario:** relleno `t6`, texto `t0`; hover `t7`. Uno solo por vista ("Actualizar").
- **Press:** `scale: .96` en `:active` con transición de 150ms ease-out. Deshabilitado a opacidad .6.
- En tablet y móvil la etiqueta se oculta y queda el icono en un cuadrado de 44px.

### Chips
- **Estado de mercado:** 20px de alto, condensada 800/12px mayúsculas. `IRREVERSIBLE` sobre `t3`, `OBSERVANDO` con contorno interior `t4` y texto `t6`, sin estado sobre `t1`.
- **Veredicto del bot:** 24px, condensada 800/14px. `ENTRA` (`t3`/`t7`), `OBSERVA` (`t1`/`t6` con contorno `t4`), `RECHAZA` (`serial-soft`/`serial`).
- **Lado:** `SÍ` sobre `t3`, `NO` sobre `serial-soft`.
- **Conteo de motivos:** píldora de 14px de radio sobre `t1`, cifra en mono.

### Cards / Containers
- **Panel:** papel `panel`, radio 12px, sin borde exterior, encabezado con regla inferior de 1px `rule`.
- **Renglón:** hover `t1` (150ms), divisiones `rule-soft`.

### Inputs / Fields
- **Búsqueda:** papel `t0`, borde 1px `rule`, radio 8px, 44px de alto, icono a la izquierda.
- **Foco:** borde `t6` más contorno de 2px `t6` desplazado 2px (el mismo foco global).

### Navigation
Pestañas en condensada 17px mayúsculas color `t6`; la activa (`aria-current`) toma `t1` y `t8`. Estado del motor a la derecha: punto de 8px `win` con pulso vivo (o `serial` si no está vivo), último ciclo y reloj en mono. En móvil, barra inferior fija con las mismas pestañas.

### Cabecera-boleto de dinero (firma)
Cinco celdas: Banca, En juego, Ganado/perdido, Cierres y folio. Fondo guilloché SVG (cuatro ondas de 1px, dos en `t2` y dos en `rose`, a opacidad .55). Etiquetas condensadas en `t6`, cifras mono 34px, pista a 13px. La celda de folio lleva el sello rojo girado "Muestra sin valor · Paper / shadow · dinero real bloqueado" (o "Solo lectura") y la serie `Serie AAAA·MM·DD — Nº 000000` en mono rojo.

### Boleto con talón (firma)
Cuerpo `t1` + talón `t2` de 210px separados por perforación de puntos. El cuerpo lleva lado, ciudad, hora, P&L en mono, pregunta enlazada, precios y barra de salida (84×6px, relleno `t6`), y un `details` técnico. El talón imprime "Por qué entró", la confianza como punto de diámetro fijo en cinco pasos (4/6/8/10/12px) y el folio rojo. Vacío, el boleto conserva su forma con el texto de espera y el talón en blanco. Los cerrados pasan a "Talones cobrados".

### Feed "Lo que decide el bot" (firma)
Registro de una fila por señal, sobre papel `panel` y separado por reglas `rule-soft` (sin tarjetas). Encima, una barra de proporción de 6px con los veredictos de las últimas seis señales (`t6` entra, `t4` observa, `serial` rechaza) cuyo ancho se anima con `flex-grow` (400ms), y su leyenda con conteos. Cada fila, en el panel ancho (≥700px de contenedor): columna de decisión (chip y hora), mercado (miniatura, ciudad en condensada, SÍ/NO, estación · día · lectura y la pregunta como único enlace) y cifras (medidor y tres valores en mono). El medidor pone la probabilidad del modelo frente al precio en una pista de 0 a 100¢: lo común en `t3` y la diferencia en `t6` (modelo sobre precio) o `serial` (precio sobre modelo); es decorativo, los números van al lado. Debajo, los motivos en píldoras (los dos primeros) y «Ver los N motivos», que abre el resto con altura animada. Cada fila entra con `animate-enter` escalonado 100ms; el medidor se descubre de izquierda a derecha (700ms). Con `prefers-reduced-motion` las entradas pasan a fade y el medidor queda quieto.

### Pizarra de mercados (Mercados de hoy)
Tabla agrupada por veredicto, sin contenedor con scroll propio: la página hace el scroll. Cabecera de columnas pegajosa bajo la barra (`top: 60px`), banda de grupo con chip y contador del conjunto filtrado completo, y filas en rejilla `32px / 1fr / 84px / 60px / 96px / 72px` (miniatura, estación y fuente, contrato, lectura, veredicto, compra). La pregunta completa de Polymarket va debajo, como único enlace de la fila (hasta dos líneas). "Mostrar 20 más" sube de 20 en 20 hasta el tope de 80. El filtro Todos/Máxima/Mínima lleva un indicador que se desliza (`transform`, 220 ms). Bajo 600 px de ancho del propio panel (`@container`) la fila pasa a tres líneas y la cabecera se oculta.

### Franja de cielo
Decorativa (`aria-hidden`). Día: degradado `sky1→sky3`, tres nubes de CSS que derivan ±40px en 60/80/95s, sol con halo. Noche: estrellas de 2px que titilan (4s) y luna en creciente por sombra interior.

### Motion
- **Entrada:** `enter` 300ms ease-out, de opacidad 0, `blur(4px)` y `translateY(12px)` a reposo. Feed escalonado 100ms; boletos con `rise` desde 200ms + 35ms por boleto; el panel de apuestas a 240ms.
- **Press:** `scale .96`, 150ms ease-out. Hover de color y fondo: 150ms ease-out.
- **Vivo:** pulso de anillo `win` de 2.4s en el punto de estado.
- Todo se monta con `motion-safe:`; con `prefers-reduced-motion` las entradas se reducen a `fade` y el scroll deja de ser suave.
- **Cambio de tema sin arrastre:** al alternar día/noche se inyecta una regla que anula toda transición, se cambia la clase `.dark`, se fuerza un reflujo y se retira en el siguiente frame. Los colores cambian de golpe, nunca se barren.

## Do's and Don'ts

### Do:
- **Do** sacar cada superficie, regla y chip de la rampa `t0`–`t8` y definir su par bajo `.dark`.
- **Do** poner toda cifra en JetBrains Mono tabular, incluso dentro de una frase.
- **Do** mantener visibles en todo ancho el modo paper/shadow y "dinero real bloqueado" (sello en escritorio, línea roja bajo la barra en móvil).
- **Do** imprimir el porqué de una apuesta en su talón y separarlo con perforación de puntos de 1px.
- **Do** usar 44px como objetivo táctil mínimo y el foco de 2px `t6` desplazado 2px.
- **Do** envolver toda animación en `motion-safe:` y dar a cada entrada su versión `fade` reducida.
- **Do** expresar confianza como diámetro de punto en la escala fija 4/6/8/10/12px.

### Don't:
- **Don't** usar `serial` como acento decorativo fuera de folio, modo paper, estado no vivo, "NO", rechazo o pérdida.
- **Don't** añadir sombras de offset duro, bordes de color ni brillos; la profundidad es tonal.
- **Don't** introducir una segunda familia display ni títulos en minúsculas.
- **Don't** volver al tablero oscuro de KPIs cripto ni al escritorio pixel/CRT anterior.
- **Don't** dejar transiciones activas durante el cambio de tema.
- **Don't** poner etiquetas en mayúscula pequeña encima de los títulos de panel: el título condensado basta.
