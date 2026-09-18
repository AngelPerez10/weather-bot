import { useMemo, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import type { DailyPnlHistory } from "@/lib/types";
import {
  buildMonthCells,
  formatUsdSigned,
  monthLabel,
  toIso,
} from "@/lib/pnlHistory";

const WEEKDAYS = ["Lu", "Ma", "Mi", "Ju", "Vi", "Sá", "Do"];

function heatClass(pnl: number | undefined, isToday: boolean): string {
  const ring = isToday
    ? "outline outline-1 outline-offset-[-1px] outline-cold/55 dark:outline-cold-dark/55 "
    : "";
  if (pnl === undefined) {
    return `${ring}bg-ink/[0.035] text-muted/70 dark:bg-white/[0.04] dark:text-muted-inv/70`;
  }
  if (pnl > 0) {
    return `${ring}${
      pnl >= 5
        ? "bg-edge/45 text-edge dark:bg-edge-dark/45 dark:text-edge-dark"
        : "bg-edge/22 text-edge dark:bg-edge-dark/28 dark:text-edge-dark"
    }`;
  }
  if (pnl < 0) {
    return `${ring}${
      pnl <= -5
        ? "bg-warm/45 text-warm dark:bg-warm-dark/45 dark:text-warm-dark"
        : "bg-warm/22 text-warm dark:bg-warm-dark/28 dark:text-warm-dark"
    }`;
  }
  return `${ring}bg-ink/10 text-muted dark:bg-white/10 dark:text-muted-inv`;
}

/** Compact amount for tiny calendar cells: +$22.7 / −$3.1 / $0 */
function formatDayAmount(n: number): string {
  const sign = n > 0 ? "+" : n < 0 ? "−" : "";
  const abs = Math.abs(n);
  if (abs >= 100) return `${sign}$${abs.toFixed(0)}`;
  if (abs >= 10) return `${sign}$${abs.toFixed(1)}`;
  return `${sign}$${abs.toFixed(2)}`;
}

export function PerformanceCalendar({ history }: { history: DailyPnlHistory }) {
  const now = new Date();
  const [cursor, setCursor] = useState({
    year: now.getFullYear(),
    month: now.getMonth(),
  });
  const [hoverIso, setHoverIso] = useState<string | null>(null);

  const cells = useMemo(
    () => buildMonthCells(cursor.year, cursor.month),
    [cursor.year, cursor.month],
  );
  const todayIso = toIso(now);
  const weekRows = Math.ceil(cells.length / 7);

  const monthPnl = useMemo(() => {
    const prefix = `${cursor.year}-${String(cursor.month + 1).padStart(2, "0")}`;
    return Object.entries(history)
      .filter(([d]) => d.startsWith(prefix))
      .reduce((s, [, v]) => s + (Number(v) || 0), 0);
  }, [history, cursor.year, cursor.month]);

  const hoverPnl = hoverIso !== null ? history[hoverIso] : undefined;

  function shiftMonth(delta: number) {
    setCursor((c) => {
      const d = new Date(c.year, c.month + delta, 1);
      return { year: d.getFullYear(), month: d.getMonth() };
    });
  }

  return (
    <section
      className="station-panel motion-safe:animate-rise flex h-full min-h-[20rem] flex-col overflow-hidden sm:min-h-[22rem] lg:min-h-0"
      style={{ animationDelay: "280ms" }}
      aria-label="Calendario de rendimiento"
    >
      <div className="shrink-0 border-b border-ink/8 px-4 py-3 dark:border-white/8">
        <div className="flex flex-col items-start gap-2 min-[360px]:flex-row min-[360px]:justify-between">
          <div className="min-w-0">
            <p className="label-mono m-0">Calendario</p>
            <p className="font-tape m-0 mt-0.5 text-lg leading-none">
              Rendimiento
            </p>
            <p className="plain m-0 mt-1.5 truncate text-sm">
              {hoverIso && hoverPnl !== undefined
                ? `${hoverIso} · ${formatUsdSigned(hoverPnl)}`
                : "PnL cerrado por día"}
            </p>
          </div>
          <p
            className={`shrink-0 font-tape text-lg tabular-nums leading-none min-[360px]:text-xl ${
              monthPnl > 0
                ? "text-edge dark:text-edge-dark"
                : monthPnl < 0
                  ? "text-warm dark:text-warm-dark"
                  : "text-muted dark:text-muted-inv"
            }`}
          >
            {formatUsdSigned(monthPnl)}
          </p>
        </div>

        <div className="mt-3 flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => shiftMonth(-1)}
            className="inline-flex min-h-11 min-w-11 cursor-pointer items-center justify-center rounded-none border border-ink/10 bg-white/40 text-ink transition hover:bg-white/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost dark:border-white/10 dark:bg-white/5 dark:text-ink-inv dark:hover:bg-white/10 dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark"
            aria-label="Mes anterior"
          >
            <ChevronLeft size={15} strokeWidth={1.75} aria-hidden />
          </button>
          <p className="m-0 text-center text-sm font-semibold tracking-tight">
            {monthLabel(cursor.year, cursor.month)}
          </p>
          <button
            type="button"
            onClick={() => shiftMonth(1)}
            className="inline-flex min-h-11 min-w-11 cursor-pointer items-center justify-center rounded-none border border-ink/10 bg-white/40 text-ink transition hover:bg-white/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost dark:border-white/10 dark:bg-white/5 dark:text-ink-inv dark:hover:bg-white/10 dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark"
            aria-label="Mes siguiente"
          >
            <ChevronRight size={15} strokeWidth={1.75} aria-hidden />
          </button>
        </div>
      </div>

      <div className="flex min-h-[20rem] flex-1 flex-col px-2.5 py-3 min-[390px]:px-4">
        <div className="mb-1.5 grid shrink-0 grid-cols-7 gap-1 min-[390px]:gap-1.5">
          {WEEKDAYS.map((d) => (
            <span
              key={d}
              className="label-mono text-center text-sm opacity-65"
            >
              {d}
            </span>
          ))}
        </div>

        <div
          className="grid min-h-0 flex-1 grid-cols-7 gap-1 min-[390px]:gap-1.5"
          style={{ gridTemplateRows: `repeat(${weekRows}, minmax(0, 1fr))` }}
        >
          {cells.map((cell, i) => {
            if (!cell) return <div key={`e-${i}`} className="min-h-0" />;
            const pnl = history[cell.iso];
            const has = pnl !== undefined;
            return (
              <button
                key={cell.iso}
                type="button"
                title={
                  has
                    ? `${cell.iso}: ${formatUsdSigned(pnl)}`
                    : `${cell.iso}: sin cierres`
                }
                onMouseEnter={() => setHoverIso(cell.iso)}
                onMouseLeave={() => setHoverIso(null)}
                onFocus={() => setHoverIso(cell.iso)}
                onBlur={() => setHoverIso(null)}
                className={`flex min-h-10 min-w-0 flex-col items-center justify-center gap-0.5 rounded-none px-0.5 py-1 transition ${heatClass(
                  pnl,
                  cell.iso === todayIso,
                )}`}
              >
                <span className="text-sm font-semibold tabular-nums leading-none">
                  {cell.day}
                </span>
                {has ? (
                  <span className="max-w-full truncate text-sm font-semibold leading-none tabular-nums opacity-90 sm:text-sm">
                    {formatDayAmount(pnl)}
                  </span>
                ) : (
                  <span className="text-sm leading-none opacity-0 sm:text-sm">
                    —
                  </span>
                )}
              </button>
            );
          })}
        </div>

        <p className="m-0 mt-3 shrink-0 text-center text-sm uppercase tracking-[0.12em] text-muted dark:text-muted-inv">
          Verde gana · naranja pierde
        </p>
      </div>
    </section>
  );
}
