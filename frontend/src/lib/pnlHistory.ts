import type { DailyPnlHistory, DailyPnlTimestamps, PnlCurvePoint } from "@/lib/types";

export type PnlRange = "1D" | "1S" | "1M" | "1A" | "YTD" | "TODO";

export const PNL_RANGES: { id: PnlRange; label: string }[] = [
  { id: "1D", label: "1D" },
  { id: "1S", label: "1S" },
  { id: "1M", label: "1M" },
  { id: "1A", label: "1A" },
  { id: "YTD", label: "YTD" },
  { id: "TODO", label: "TODO" },
];

function toIso(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function startOfDay(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}

function addDays(d: Date, n: number): Date {
  const next = new Date(d);
  next.setDate(next.getDate() + n);
  return next;
}

export function rangeStart(range: PnlRange, today = new Date()): Date {
  const base = startOfDay(today);
  switch (range) {
    case "1D":
      return base;
    case "1S":
      return addDays(base, -6);
    case "1M":
      return addDays(base, -29);
    case "1A":
      return addDays(base, -364);
    case "YTD":
      return new Date(base.getFullYear(), 0, 1);
    case "TODO":
      return new Date(1970, 0, 1);
  }
}

function rangeStartUnix(range: PnlRange, today = new Date()): number {
  return Math.floor(rangeStart(range, today).getTime() / 1000);
}

export function sortedDailyEntries(
  history: DailyPnlHistory,
): { date: string; daily: number }[] {
  return Object.entries(history)
    .map(([date, daily]) => ({ date, daily: Number(daily) || 0 }))
    .sort((a, b) => a.date.localeCompare(b.date));
}

/** Running cumulative PnL series from daily buckets (calendar fallback). */
export function cumulativeSeries(
  history: DailyPnlHistory,
  range: PnlRange,
  today = new Date(),
): { date: string; cumulative: number; daily: number }[] {
  const entries = sortedDailyEntries(history);
  if (entries.length === 0) return [];

  let running = 0;
  const full = entries.map(({ date, daily }) => {
    running += daily;
    return { date, daily, cumulative: running };
  });

  if (range === "TODO") return full;

  const startIso = toIso(rangeStart(range, today));
  const endIso = toIso(startOfDay(today));
  const inRange = full.filter((p) => p.date >= startIso && p.date <= endIso);
  if (inRange.length > 0) return inRange;

  const lastBefore = [...full].reverse().find((p) => p.date < startIso);
  if (!lastBefore) return [];
  return [{ date: endIso, daily: 0, cumulative: lastBefore.cumulative }];
}

/** Dense day-by-day series when no per-close curve exists. */
export function plotSeries(
  history: DailyPnlHistory,
  range: PnlRange,
  today = new Date(),
): { date: string; cumulative: number; daily: number }[] {
  const entries = sortedDailyEntries(history);
  if (entries.length === 0) return [];

  const byDate = new Map<string, { daily: number; cumulative: number }>();
  let running = 0;
  for (const { date, daily } of entries) {
    running += daily;
    byDate.set(date, { daily, cumulative: running });
  }

  const end = startOfDay(today);
  const firstTrade = startOfDay(new Date(`${entries[0].date}T12:00:00`));

  let start: Date;
  if (range === "TODO") {
    start = addDays(firstTrade, -21);
  } else if (range === "1D") {
    start = addDays(firstTrade, -1);
  } else {
    start = rangeStart(range, today);
  }

  const points: { date: string; cumulative: number; daily: number }[] = [];
  let lastCum = 0;
  for (const { date, daily } of entries) {
    if (date < toIso(start)) lastCum += daily;
    else break;
  }

  for (let d = new Date(start); d <= end; d = addDays(d, 1)) {
    const iso = toIso(d);
    const hit = byDate.get(iso);
    if (hit) {
      lastCum = hit.cumulative;
      points.push({ date: iso, daily: hit.daily, cumulative: hit.cumulative });
    } else {
      points.push({ date: iso, daily: 0, cumulative: lastCum });
    }
  }

  if (points.length === 1) {
    const only = points[0];
    points.unshift({
      date: toIso(addDays(new Date(`${only.date}T12:00:00`), -1)),
      daily: 0,
      cumulative: only.cumulative - only.daily,
    });
  }

  return points;
}

export type EquityPlotPoint = {
  ts: number;
  date: string;
  cumulative: number;
  daily: number;
  synthetic?: boolean;
};

/** Real closes only (no step holds) — smooth path is drawn in the chart. */
export function plotEquityCurve(
  curve: PnlCurvePoint[],
  range: PnlRange,
  today = new Date(),
): EquityPlotPoint[] {
  if (curve.length === 0) return [];

  const startUnix = rangeStartUnix(range, today);
  const endUnix = Math.floor(today.getTime() / 1000) + 1;

  let baseline = 0;
  const inRange: PnlCurvePoint[] = [];
  for (const point of curve) {
    if (point.ts < startUnix) {
      baseline = point.cumulative;
      continue;
    }
    if (point.ts > endUnix) break;
    inRange.push(point);
  }

  if (inRange.length === 0) {
    return [
      {
        ts: startUnix,
        date: toIso(rangeStart(range, today)),
        cumulative: baseline,
        daily: 0,
        synthetic: true,
      },
      {
        ts: endUnix,
        date: toIso(startOfDay(today)),
        cumulative: baseline,
        daily: 0,
        synthetic: true,
      },
    ];
  }

  const first = inRange[0];
  const points: EquityPlotPoint[] = [
    {
      ts: Math.max(startUnix, first.ts - Math.max(60, Math.floor((first.ts - startUnix) * 0.08) || 60)),
      date: first.day || toIso(new Date(first.ts * 1000)),
      cumulative: baseline,
      daily: 0,
      synthetic: true,
    },
  ];

  for (const point of inRange) {
    points.push({
      ts: point.ts,
      date: point.day,
      cumulative: point.cumulative,
      daily: point.pnl,
    });
  }

  return points;
}

export function formatUsdSigned(n: number): string {
  const sign = n > 0 ? "+" : n < 0 ? "−" : "";
  return `${sign}$${Math.abs(n).toFixed(2)}`;
}

export function monthLabel(year: number, monthIndex: number): string {
  const d = new Date(year, monthIndex, 1);
  const raw = d.toLocaleDateString("es-MX", { month: "long", year: "numeric" });
  return raw.charAt(0).toUpperCase() + raw.slice(1);
}

export function buildMonthCells(year: number, monthIndex: number) {
  const first = new Date(year, monthIndex, 1);
  const mondayOffset = (first.getDay() + 6) % 7;
  const daysInMonth = new Date(year, monthIndex + 1, 0).getDate();
  const cells: ({ iso: string; day: number } | null)[] = [];
  for (let i = 0; i < mondayOffset; i++) cells.push(null);
  for (let day = 1; day <= daysInMonth; day++) {
    cells.push({
      day,
      iso: toIso(new Date(year, monthIndex, day)),
    });
  }
  while (cells.length % 7 !== 0) cells.push(null);
  return cells;
}

export { toIso, startOfDay };

/** Build calendar + equity-curve inputs from closed paper trades. */
export function buildPnlFromTrades(trades: {
  pnl: string | number;
  closed_at: string;
  outcome?: string;
  market_id?: string;
}[]): {
  daily: DailyPnlHistory;
  at: DailyPnlTimestamps;
  lastTs: number;
  curve: PnlCurvePoint[];
} {
  const sorted = [...trades].sort(
    (a, b) => new Date(a.closed_at).getTime() - new Date(b.closed_at).getTime(),
  );

  const daily: DailyPnlHistory = {};
  const at: DailyPnlTimestamps = {};
  const curve: PnlCurvePoint[] = [];
  let cumulative = 0;
  let lastTs = 0;

  for (const trade of sorted) {
    const closed = new Date(trade.closed_at);
    if (Number.isNaN(closed.getTime())) continue;
    const ts = Math.floor(closed.getTime() / 1000);
    const day = toIso(closed);
    const pnl = Number(trade.pnl) || 0;
    cumulative += pnl;
    daily[day] = (daily[day] ?? 0) + pnl;
    at[day] = ts;
    lastTs = ts;
    curve.push({
      ts,
      pnl,
      cumulative,
      day,
      outcome: trade.outcome,
      market_id: trade.market_id,
    });
  }

  return { daily, at, lastTs, curve };
}
