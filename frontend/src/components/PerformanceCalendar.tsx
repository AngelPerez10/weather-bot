import { useMemo, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import type { DailyPnlHistory } from "@/lib/types";
import {
  buildMonthCells,
  formatUsdSigned,
  monthLabel,
  toIso,
} from "@/lib/pnlHistory";

const WEEKDAYS = ["Lu","Ma","Mi","Ju","Vi","Sá","Do"];

function heatClass(pnl: number | undefined, isToday: boolean): string {
  const ring = isToday ? "outline outline-1 outline-offset-[-1px] outline-t6 " : "";
  if (pnl === undefined || pnl === 0) return ring + "bg-t1 text-muted";
  if (pnl > 0) return ring + (pnl >= 5 ? "bg-t4 text-t8" : "bg-t3 text-t7");
  return ring + "bg-serial-soft text-serial";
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
  const [cursor, setCursor] = useState({ year: now.getFullYear(), month: now.getMonth() });
  const [hoverIso, setHoverIso] = useState<string | null>(null);
  const cells = useMemo(() => buildMonthCells(cursor.year, cursor.month), [cursor.year, cursor.month]);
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
    <section className="boleto-panel boleto-calendar" aria-label="Calendario de rendimiento">
      <header className="boleto-panel-heading">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0">
            <h2 className="section-title">Calendario · Rendimiento</h2>
            <p className="plain m-0 mt-1.5 truncate text-sm">
              {hoverIso && hoverPnl !== undefined ? `${hoverIso} · ${formatUsdSigned(hoverPnl)}` : "PnL cerrado por día"}
            </p>
          </div>
          <p className={`m-0 shrink-0 font-mono text-lg ${monthPnl > 0 ? "text-t6" : monthPnl < 0 ? "text-serial" : "text-muted"}`}>
            {formatUsdSigned(monthPnl)}
          </p>
        </div>
        <div className="mt-3 flex items-center justify-between gap-2">
          <button type="button" onClick={() => shiftMonth(-1)} className="boleto-button" aria-label="Mes anterior">
            <ChevronLeft size={15} strokeWidth={1.75} aria-hidden />
          </button>
          <p className="m-0 text-center text-sm font-semibold tracking-tight">{monthLabel(cursor.year, cursor.month)}</p>
          <button type="button" onClick={() => shiftMonth(1)} className="boleto-button" aria-label="Mes siguiente">
            <ChevronRight size={15} strokeWidth={1.75} aria-hidden />
          </button>
        </div>
      </header>
      <div className="cal">
        <div className="mb-1.5 grid grid-cols-7 gap-1.5">
          {WEEKDAYS.map((d) => <span key={d} className="dow">{d}</span>)}
        </div>
        <div className="calendar-cells" style={{ gridTemplateRows: `repeat(${weekRows}, minmax(0, 1fr))` }}>
          {cells.map((cell, i) => {
            if (!cell) return <div key={`e-${i}`} className="min-h-0" />;
            const pnl = history[cell.iso];
            const has = pnl !== undefined;
            return (
              <button key={cell.iso} type="button"
                title={has ? `${cell.iso}: ${formatUsdSigned(pnl)}` : `${cell.iso}: sin cierres`}
                onMouseEnter={() => setHoverIso(cell.iso)} onMouseLeave={() => setHoverIso(null)}
                onFocus={() => setHoverIso(cell.iso)} onBlur={() => setHoverIso(null)}
                className={`calendar-day ${heatClass(pnl, cell.iso === todayIso)}`}>
                <span className="calendar-number">{cell.day}</span>
                {has ? <span className="calendar-amount">{formatDayAmount(pnl)}</span>
                  : <span className="calendar-amount opacity-0">—</span>}
              </button>
            );
          })}
        </div>
        <p className="m-0 mt-3 text-center text-sm uppercase tracking-[0.12em] text-muted">Verde gana · naranja pierde</p>
      </div>
    </section>
  );
}
