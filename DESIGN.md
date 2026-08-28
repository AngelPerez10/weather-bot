# Design System

<!-- impeccable:design-schema 1 -->

---
name: Weather Bot
description: Desk de estación meteorológica paper/shadow — cielo animado, tipografía pixel CRT, paneles frost.
colors:
  sky-day-top: "#cfe6f7"
  sky-day-mid: "#9ec9e8"
  sky-day-bot: "#7eb0d6"
  sky-night-top: "#060914"
  sky-night-mid: "#0e1628"
  sky-night-bot: "#15233a"
  ink: "#14324a"
  ink-inv: "#e8f1fa"
  muted: "#5a7388"
  muted-inv: "#93a9bd"
  frost: "#f4f9fc"
  frost-dark: "#111a2b"
  cold: "#2f6f9f"
  cold-dark: "#6db3e8"
  warm: "#d66a2e"
  warm-dark: "#f0a06a"
  edge: "#1f8a5a"
  edge-dark: "#4ad69a"
  star: "#eef4ff"
typography:
  display:
    fontFamily: "Press Start 2P, VT323, monospace"
    fontSize: "clamp(0.85rem, 2.5vw, 1.15rem)"
    fontWeight: 400
    lineHeight: 1.35
    letterSpacing: "0"
  body:
    fontFamily: "VT323, Courier New, monospace"
    fontSize: "1.25rem"
    fontWeight: 400
    lineHeight: 1.35
    letterSpacing: "0.02em"
  machine:
    fontFamily: "VT323, Courier New, monospace"
    fontSize: "1.65rem"
    fontWeight: 400
    lineHeight: 1.1
    letterSpacing: "0"
rounded:
  none: "0px"
spacing:
  sm: "8px"
  md: "16px"
  lg: "24px"
components:
  station-panel:
    backgroundColor: "{colors.frost}"
    textColor: "{colors.ink}"
    rounded: "{rounded.none}"
    padding: "16px 20px"
  pixel-btn:
    backgroundColor: "{colors.cold}"
    textColor: "{colors.frost}"
    typography: "{typography.display}"
    rounded: "{rounded.none}"
    padding: "10px 14px"
---

## Overview

Weather Bot desk is a **meteorological research station** UI: animated day/night sky behind a frosted instrument desk, pixel CRT type (Press Start 2P + VT323), hard offset panel chrome. Mode is **Operate**. Spanish copy; **paper/shadow** is always visible. Single scroll of banca → mercados → posiciones → historial → análisis — no acetate tab manual.

World lineage: restored operator-preferred station desk (pre–acetate redesign). Code-led.

## Colors

- Day sky: cool blue gradient (`#cfe6f7` → `#7eb0d6`) with sun and drifting clouds.
- Night sky: deep navy (`#060914` → `#15233a`) with moon, stars, soft aurora.
- Panels: frost `#f4f9fc` / frost-dark `#111a2b` with ink `#14324a`.
- Accents: cold blue for chrome, warm for alerts/losses, edge green for wins.
- Dark mode keeps the same instrument language over the night sky.

## Typography

- **Press Start 2P** for brand display and section titles (pixel voice).
- **VT323** for body, labels, and machine numbers (tape readout).
- No editorial serif/grotesk pairing. No Garamond/Archivo.

## Layout

- `desk-shell` max-width centered; `SkyBackdrop` fixed at z-0 under z-10 content.
- Vertical stack: StationHeader → BotControls → PnlStrip → Markets → Positions → Closed trades → Calendar + PnL chart → footer.
- Panels use `station-panel` borders and hard offset shadows; gap rhythm `space-y-3` / `sm:space-y-5`.
- Responsive grids for strip cells, position tickets, and calendar/chart split (`lg` two-column).

## Elevation & Depth

- Hard offset shadows (`3px 3px 0`) intentional for pixel/neobrutal station chrome.
- Sky layers animate behind translucent frost panels.
- Motion: rise (panel entrance), twinkle, cloud drift, aurora, float, CRT scan/flicker, live pulse — respect `prefers-reduced-motion`.

## Shapes

- Square corners everywhere. Pixel buttons and icon badges with 1–2px ink borders.
- No rounded-full pills except tiny status dots.

## Components

- **SkyBackdrop**: day sun/clouds or night moon/stars/aurora.
- **StationHeader** + **BotControls**: service status, theme, refresh.
- **PnlStrip**, **WeatherMarketsPanel**, **PositionsPanel**, **ClosedTradesTable**, **PerformanceCalendar**, **PnlChart**.
- No ManualShell / acetate tabs.

## Do's and Don'ts

**Do**

- Keep the animated sky and pixel type as identity.
- Keep paper/shadow language in UI copy.
- Preserve instrument scanability (banca and positions early in the scroll).

**Don't**

- Reintroduce acetate tab boards, Archivo/Garamond, or warm board-room grey ground.
- Nest cards inside cards.
- Soften into generic SaaS dashboard chrome.
- Invent live-trading claims or wallet-copy signals.
