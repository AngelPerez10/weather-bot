import { useMemo } from "react";
import { ListChecks } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import type { PaperClosedTrade } from "@/lib/types";

function formatCents(price: number): string {
  return `${Math.round(price * 100)}¢`;
}

export function ClosedTradesTable({ trades }: { trades: PaperClosedTrade[] }) {
  const recent = useMemo(
    () =>
      [...trades]
        .sort(
          (a, b) =>
            new Date(b.closed_at).getTime() - new Date(a.closed_at).getTime(),
        )
        .slice(0, 10),
    [trades],
  );

  return (
    <section
      className="station-panel w-full min-w-0 overflow-hidden motion-safe:animate-rise"
      style={{ animationDelay: "280ms" }}
      aria-label="Apuestas cerradas ganadas y perdidas"
    >
      <div className="border-b border-ink/8 px-4 py-3 sm:px-5 dark:border-white/8">
        <div className="flex min-w-0 items-start gap-3">
          <IconBadge icon={ListChecks} className="mt-0.5" />
          <div>
            <p className="label-mono m-0 mb-1">Historial</p>
            <h2 className="section-title">Redeems cerrados</h2>
            <p className="plain m-0 mt-1.5">
              Últimas 10 apuestas meteorológicas liquidadas o cerradas.
            </p>
          </div>
        </div>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[48rem] border-collapse text-left text-sm">
          <thead className="bg-frost/60 dark:bg-frost-dark/60">
            <tr className="border-b border-ink/8 dark:border-white/8">
              {["Resultado", "Mercado", "Lado", "Apostado", "Entrada", "PnL", "Cierre"].map(
                (heading) => (
                  <th key={heading} className="label-mono px-4 py-2.5 font-medium sm:px-5">
                    {heading}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {recent.map((trade, i) => {
              const pnl = Number(trade.pnl);
              const win = pnl >= 0;
              const shares = Number(trade.shares);
              const entry = Number(trade.entry_average);
              const invested = shares * entry;
              return (
                <tr
                  key={trade.trade_id}
                  style={{
                    animationDelay: `${320 + i * 45}ms`,
                    boxShadow: `inset 3px 0 0 0 ${win ? "var(--color-edge)" : "var(--color-warm)"}`,
                  }}
                  className="station-row motion-safe:animate-rise border-b border-ink/6 dark:border-white/6"
                >
                  <td
                    className={`px-4 py-3 font-semibold sm:px-5 ${
                      win ? "text-edge dark:text-edge-dark" : "text-warm dark:text-warm-dark"
                    }`}
                  >
                    {win ? "Ganada" : "Perdida"}
                  </td>
                  <td className="max-w-md px-4 py-3 font-medium sm:px-5">{trade.title}</td>
                  <td className="px-4 py-3">{trade.outcome}</td>
                  <td className="px-4 py-3 tabular-nums" title={`${shares.toFixed(2)} acciones`}>
                    ${invested.toFixed(2)}
                  </td>
                  <td className="px-4 py-3 tabular-nums">{formatCents(entry)}</td>
                  <td
                    className={`px-4 py-3 font-semibold tabular-nums ${
                      win ? "text-edge dark:text-edge-dark" : "text-warm dark:text-warm-dark"
                    }`}
                  >
                    {win ? "+" : ""}${pnl.toFixed(2)}
                  </td>
                  <td className="px-4 py-3 tabular-nums">
                    {new Date(trade.closed_at).toLocaleString("es-MX")}
                  </td>
                </tr>
              );
            })}
          </tbody>
          {recent.length === 0 && (
            <caption className="px-4 py-10 text-center plain text-sm sm:px-5">
              Todavía no hay apuestas cerradas.
            </caption>
          )}
        </table>
      </div>
    </section>
  );
}
