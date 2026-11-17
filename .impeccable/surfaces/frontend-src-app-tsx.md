---
version: 1
slug: "frontend-src-app-tsx"
primary_target: "frontend/src/App.tsx"
related_targets: []
---

scope: Weather desk root (Operate)
audience: operador único, escritorio, sesiones largas (día y noche)
task: leer estado del motor, dinero y apuestas abiertas con su porqué; vigilar mercados y rendimiento; revisar historial
direction: Boleto de Pronósticos (THE ROLL, elegido por el usuario 2026-11-13)
memorable: apuestas como boletos foliados con talón perforado donde va impreso el porqué del bot; sello MUESTRA SIN VALOR = paper/shadow
constraints: español; paper/shadow y "dinero real bloqueado" siempre visibles; día/noche + cielo animado (compromiso de marca); sin chat; sin funciones nuevas ni quitadas; datos sólo de la API existente
mockup: .impeccable/mocks/weather-ai-redesign/a-boleto/index.html (+ desktop.png, desktop-noche.png, mobile.png)

## Direction contract

THESIS: El panel es un talonario: cada apuesta paper es un boleto foliado cuyo talón lleva impreso el porqué del bot, y el sello "Muestra sin valor" declara el modo paper/shadow. Rechaza el dashboard oscuro de KPIs cripto y el desk pixel/CRT anterior.

OWN-WORLD: Rampa única de 9 tintas de seguridad verde menta→verde billete (#f7fbf8…#1d2b27) más rojo de folio #a52b23 (oscurecido desde #b8322a por contraste AA) y rosa de seguridad; noche = misma rampa invertida sobre #0c1a16 con cielo estrellado. Sofia Sans Extra Condensed en mayúsculas para títulos y etiquetas, Sofia Sans para texto, JetBrains Mono tabular para toda cifra. Guilloché SVG en la cabecera de dinero, perforación de puntos a 1 px, radios 6–12 px, sombras suaves con offset, sin bordes de color.

STORY: El operador ve en 3 s si el motor está activo y en paper, cuánto hay en banca/en juego/ganado y cuántos cierres; después lee cada apuesta abierta con su talón (por qué entró, confianza, folio = market_id), los mercados de hoy filtrables junto al rendimiento (curva y calendario); abajo, talones cobrados.

FIRST VIEWPORT: Barra superior pegajosa 60 px (marca, pestañas Control/Mercados/Historial, estado con punto vivo y último ciclo, reloj, Día/noche, Actualizar primario verde billete). Franja de cielo animado 200 px a todo ancho; sobre ella, montada −120 px, la cabecera-boleto de dinero en 5 celdas (Banca, En juego, Ganado/perdido, Cierres, folio con sello rojo "Muestra sin valor · paper/shadow · dinero real bloqueado"). Debajo, Apuestas abiertas (boletos) a todo el ancho; luego rejilla 1.25fr/1fr de igual altura: izquierda Mercados de hoy (segmentado, búsqueda, cuerpo con scroll interno), derecha rendimiento (curva sobre calendario); al final, talones cobrados.

FORM: Boleto de quiniela/Pronósticos, candidato 6 de 7 de la lista propia. seed:27c950fbf40b125d. Raises: rampa tonal única (Registro de exposición), confianza como diámetro de punto en escala fija de 5 pasos (Atlas estelar), una sola familia condensada para títulos/etiquetas (Anuario), toda regla y perforación a 1 px (Riel central). Firma: el boleto con talón perforado; interacción firma: al cargar, las filas de mercados entran con opacidad+blur 4px+12px en 300 ms ease-out escalonado 100 ms; al cerrarse una apuesta su talón pasa a "Talones cobrados".

FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance


## Actualización 2026-11-17

Se retiró «Lo que decide el bot» (pedido del usuario) y se reorganizó la página: dinero, apuestas abiertas a todo el ancho, fila de vigilancia (mercados + rendimiento, igual altura, mercados con scroll interno) e historial al final. Bajo 1180 px se apila y el rendimiento sube sobre la lista larga de mercados. Evidencia: `.impeccable/review/ops-layout/`.
