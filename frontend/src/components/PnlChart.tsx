import { useId, useMemo, useRef, useState } from "react";
import type { DailyPnlHistory, PnlCurvePoint } from "@/lib/types";
import {
  PNL_RANGES,
  type PnlRange,
  formatUsdSigned,
  plotEquityCurve,
  plotSeries,
} from "@/lib/pnlHistory";
import { TrendingDown, TrendingUp } from "lucide-react";

const VW = 720;
const VH = 220;
const PAD = { top: 12, right: 8, bottom: 8, left: 8 };

type Pt = {
  x: number;
  y: number;
  date: string;
  ts: number;
  cumulative: number;
  daily: number;
  synthetic?: boolean;
};

/** Catmull-Rom → cubic bezier (Polymarket-smooth equity line). */
function smoothPath(points: { x: number; y: number }[]): {
  line: string;
  area: string;
} {
  if (points.length === 0) return { line: "", area: "" };
  if (points.length === 1) {
    const p = points[0];
    const line = `M ${PAD.left} ${p.y} L ${p.x} ${p.y}`;
    return {
      line,
      area: `${line} L ${p.x} ${VH - PAD.bottom} L ${PAD.left} ${VH - PAD.bottom} Z`,
    };
  }
  if (points.length === 2) {
    const [a, b] = points;
    const line = `M ${a.x.toFixed(2)} ${a.y.toFixed(2)} L ${b.x.toFixed(2)} ${b.y.toFixed(2)}`;
    return {
      line,
      area: `${line} L ${b.x.toFixed(2)} ${VH - PAD.bottom} L ${a.x.toFixed(2)} ${VH - PAD.bottom} Z`,
    };
  }

  let line = `M ${points[0].x.toFixed(2)} ${points[0].y.toFixed(2)}`;
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[i === 0 ? i : i - 1];
    const p1 = points[i];
    const p2 = points[i + 1];
    const p3 = points[i + 2] ?? p2;
    const cp1x = p1.x + (p2.x - p0.x) / 6;
    const cp1y = p1.y + (p2.y - p0.y) / 6;
    const cp2x = p2.x - (p3.x - p1.x) / 6;
    const cp2y = p2.y - (p3.y - p1.y) / 6;
    line += ` C ${cp1x.toFixed(2)} ${cp1y.toFixed(2)}, ${cp2x.toFixed(2)} ${cp2y.toFixed(2)}, ${p2.x.toFixed(2)} ${p2.y.toFixed(2)}`;
  }

  const first = points[0];
  const last = points[points.length - 1];
  const area = `${line} L ${last.x.toFixed(2)} ${VH - PAD.bottom} L ${first.x.toFixed(2)} ${VH - PAD.bottom} Z`;
  return { line, area };
}

function rangeCaption(range: PnlRange): string {
  switch (range) {
    case "1D":
      return "Hoy";
    case "1S":
      return "Última semana";
    case "1M":
      return "Último mes";
    case "1A":
      return "Último año";
    case "YTD":
      return "Año en curso";
    case "TODO":
      return "Todo el historial";
  }
}

function formatStamp(when: Date): string {
  const months = [
    "ene",
    "feb",
    "mar",
    "abr",
    "may",
    "jun",
    "jul",
    "ago",
    "sep",
    "oct",
    "nov",
    "dic",
  ];
  const timePart = when
    .toLocaleTimeString("es-MX", {
      hour: "numeric",
      minute: "2-digit",
      hour12: true,
    })
    .toLowerCase();
  return `${when.getDate()} ${months[when.getMonth()]}, ${when.getFullYear()} ${timePart}`;
}

export function PnlChart({
  history,
  curve = [],
  dayTimes = {},
  lastTs = 0,
  wins = 0,
  losses = 0,
}: {
  history: DailyPnlHistory;
  curve?: PnlCurvePoint[];
  dayTimes?: Record<string, number>;
  lastTs?: number;
  wins?: number;
  losses?: number;
}) {
  const [range, setRange] = useState<PnlRange>("1D");
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const svgRef = useRef<SVGSVGElement>(null);
  const gid = useId().replace(/:/g, "");

  const plot = useMemo(() => {
    if (curve.length > 0) return plotEquityCurve(curve, range);
    return plotSeries(history, range).map((p, i) => ({
      ts:
        (dayTimes[p.date] || 0) ||
        Math.floor(new Date(`${p.date}T12:00:00`).getTime() / 1000) + i,
      date: p.date,
      cumulative: p.cumulative,
      daily: p.daily,
      synthetic: Math.abs(p.daily) < 1e-9,
    }));
  }, [curve, history, range, dayTimes]);

  const chart = useMemo(() => {
    if (plot.length === 0) return null;

    const values = plot.map((p) => p.cumulative);
    let min = Math.min(...values);
    let max = Math.max(...values);
    if (min === max) {
      min -= 1;
      max += 1;
    }
    // Breathing room like Polymarket sparkline
    const pad = (max - min) * 0.18 || 1;
    min -= pad * 0.45;
    max += pad * 0.55;
    const span = max - min;
    const innerW = VW - PAD.left - PAD.right;
    const innerH = VH - PAD.top - PAD.bottom;
    const n = plot.length;

    // Even index spacing → continuous Polymarket-like flow (no stacked steps)
    const points: Pt[] = plot.map((p, i) => ({
      x: PAD.left + (n === 1 ? innerW / 2 : (i / (n - 1)) * innerW),
      y: PAD.top + (1 - (p.cumulative - min) / span) * innerH,
      date: p.date,
      ts: p.ts,
      cumulative: p.cumulative,
      daily: p.daily,
      synthetic: p.synthetic,
    }));

    const last = points[points.length - 1];
    return {
      points,
      paths: smoothPath(points),
      positive: (last?.cumulative ?? 0) >= 0,
    };
  }, [plot]);

  const active =
    chart && hoverIdx !== null
      ? chart.points[hoverIdx]
      : chart?.points[chart.points.length - 1];

  const displayValue = active?.cumulative ?? 0;
  const up = displayValue > 0;
  const down = displayValue < 0;
  const TrendIcon = down ? TrendingDown : TrendingUp;

  function onMove(clientX: number) {
    if (!chart || !svgRef.current) return;
    const rect = svgRef.current.getBoundingClientRect();
    const x = ((clientX - rect.left) / rect.width) * VW;
    // Prefer snapping to real closes
    let best = 0;
    let bestDist = Infinity;
    for (let i = 0; i < chart.points.length; i++) {
      const d = Math.abs(chart.points[i].x - x);
      if (d < bestDist) {
        bestDist = d;
        best = i;
      }
    }
    setHoverIdx(best);
  }

  const stamp = useMemo(() => {
    if (active?.ts && active.ts > 0 && !active.synthetic) {
      return formatStamp(new Date(active.ts > 1e12 ? active.ts : active.ts * 1000));
    }
    const unix = (active?.date ? dayTimes[active.date] : 0) || lastTs || 0;
    if (unix > 0) return formatStamp(new Date(unix > 1e12 ? unix : unix * 1000));
    return rangeCaption(range);
  }, [active, dayTimes, lastTs, range]);

  const stepHint =
    active && !active.synthetic && Math.abs(active.daily) > 1e-9
      ? ` · ${active.daily >= 0 ? "+" : "−"}$${Math.abs(active.daily).toFixed(2)}`
      : "";

  return (
    <section
      className="station-panel motion-safe:animate-rise flex h-full min-h-[20rem] flex-col overflow-hidden sm:min-h-[22rem] lg:min-h-0"
      style={{ animationDelay: "280ms" }}
      aria-label="Beneficio y pérdida"
    >
      {/* Polymarket-style header */}
      <div className="flex min-w-0 items-start justify-between gap-3 px-4 pt-4 sm:px-5 sm:pt-5">
        <div className="min-w-0">
          <p className="m-0 flex items-center gap-1.5 text-base font-medium text-muted dark:text-muted-inv">
            <TrendIcon
              size={14}
              strokeWidth={2.25}
              className={
                up
                  ? "text-edge dark:text-edge-dark"
                  : down
                    ? "text-warm dark:text-warm-dark"
                    : "text-muted dark:text-muted-inv"
              }
              aria-hidden
            />
            Beneficio / pérdida
          </p>
          <p
            className={`font-tape m-0 mt-1.5 text-xl leading-none sm:text-2xl ${
              up
                ? "text-edge dark:text-edge-dark"
                : down
                  ? "text-warm dark:text-warm-dark"
                  : "text-ink dark:text-ink-inv"
            }`}
          >
            {formatUsdSigned(displayValue)}
          </p>
          <p className="m-0 mt-2 text-base tabular-nums text-muted dark:text-muted-inv">
            {stamp}
            {stepHint}
          </p>
          <p className="m-0 mt-3 flex gap-4 text-base tabular-nums text-muted dark:text-muted-inv">
            <span>
              Ganadas{" "}
              <strong className="font-semibold text-edge dark:text-edge-dark">
                {wins}
              </strong>
            </span>
            <span>
              Perdidas{" "}
              <strong className="font-semibold text-warm dark:text-warm-dark">
                {losses}
              </strong>
            </span>
          </p>
        </div>

        <div
          className="flex shrink-0 flex-wrap justify-end gap-0.5"
          role="tablist"
          aria-label="Rango"
        >
          {PNL_RANGES.map((r) => {
            const on = range === r.id;
            return (
              <button
                key={r.id}
                type="button"
                role="tab"
                aria-selected={on}
                onClick={() => setRange(r.id)}
                className={`min-h-8 rounded-sm px-2.5 text-sm font-semibold uppercase tracking-wide transition ${
                  on
                    ? "bg-cold/15 text-cold dark:bg-[#1a3a6e] dark:text-[#5b9fff]"
                    : "text-muted hover:text-ink dark:text-muted-inv dark:hover:text-ink-inv"
                }`}
              >
                {r.label}
              </button>
            );
          })}
        </div>
      </div>

      {/* Axis-free sparkline area */}
      <div className="relative mt-2 flex min-h-0 min-w-0 flex-1 flex-col justify-end px-1 pb-2 sm:px-2 sm:pb-3">
        {!chart ? (
          <p className="plain m-0 flex min-h-[11rem] flex-1 items-center justify-center text-center text-sm">
            Aún no hay cierres en este periodo.
          </p>
        ) : (
          <svg
            ref={svgRef}
            viewBox={`0 0 ${VW} ${VH}`}
            className="h-auto min-h-[10.5rem] w-full flex-1 sm:min-h-[12rem]"
            role="img"
            aria-label="Curva de beneficio y pérdida"
            onPointerMove={(e) => onMove(e.clientX)}
            onPointerLeave={() => setHoverIdx(null)}
          >
            <defs>
              <linearGradient id={`stroke-${gid}`} x1="0" y1="0" x2="1" y2="0">
                <stop offset="0%" stopColor="#7c3aed" />
                <stop offset="45%" stopColor="#3b82f6" />
                <stop offset="100%" stopColor="#38bdf8" />
              </linearGradient>
              <linearGradient id={`fill-${gid}`} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="#3b82f6" stopOpacity="0.35" />
                <stop offset="55%" stopColor="#3b82f6" stopOpacity="0.08" />
                <stop offset="100%" stopColor="#3b82f6" stopOpacity="0" />
              </linearGradient>
            </defs>

            <path d={chart.paths.area} fill={`url(#fill-${gid})`} />
            {/* The bank curve draws itself once on mount; the dash length is a
                generous over-estimate so any real path finishes the sweep. */}
            <path
              d={chart.paths.line}
              fill="none"
              stroke={`url(#stroke-${gid})`}
              strokeWidth="2.75"
              strokeLinecap="round"
              strokeLinejoin="round"
              className="motion-safe:animate-draw"
              style={{ strokeDasharray: 2600, ["--spark-len" as string]: 2600 }}
            />

            {active ? (
              <>
                <line
                  x1={active.x}
                  x2={active.x}
                  y1={PAD.top}
                  y2={VH - PAD.bottom}
                  stroke="currentColor"
                  strokeOpacity="0.12"
                />
                <circle
                  cx={active.x}
                  cy={active.y}
                  r="5.5"
                  className="fill-frost dark:fill-[#0b1220]"
                  stroke="#38bdf8"
                  strokeWidth="2.5"
                />
              </>
            ) : null}
          </svg>
        )}
      </div>
    </section>
  );
}
