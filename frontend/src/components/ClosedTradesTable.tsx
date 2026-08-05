import { IconBadge } from "@/components/IconBadge";
import { formatOutcomeLabel, localizeCityName, localizeMarketTitle } from "@/lib/marketText";
import type { ClosedTrade } from "@/lib/types";
import { ListChecks } from "lucide-react";
import { useMemo, useState } from "react";

type Filter = "all" | "win" | "loss" | "flat";

function formatUsd(n: number): string {
  const sign = n > 0 ? "+" : n < 0 ? "−" : "";
  return `${sign}$${Math.abs(n).toFixed(2)}`;
}

function formatCents(price: number): string {
  return `${Math.round(price * 100)}¢`;
}

function formatClosedAt(ts: number): string {
  if (!ts) return "—";
  const date = new Date(ts * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString("es-MX", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatDay(day: string): string {
  if (!day || day === "—") return "—";
  const parsed = new Date(`${day}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return day;
  return parsed.toLocaleDateString("es-MX", {
    day: "numeric",
    month: "short",
  });
}

function tradeHeadline(trade: ClosedTrade): string {
  if (trade.city && trade.city !== "—" && trade.city !== "unknown") {
    return localizeCityName(trade.city);
  }
  return localizeMarketTitle(trade.title);
}

export function ClosedTradesTable({ trades }: { trades: ClosedTrade[] }) {
  const [filter, setFilter] = useState<Filter>("all");

  // Show only the latest ten completed operations, even when the API returns
  // a longer history. Sorting here keeps the panel correct if records arrive
  // out of order.
  const recentTrades = useMemo(
    () =>
      [...trades]
        .sort((a, b) => b.closed_ts - a.closed_ts)
        .slice(0, 10),
    [trades],
  );

  const wins = recentTrades.filter((t) => t.result === "win").length;
  const losses = recentTrades.filter((t) => t.result === "loss").length;
  const flats = recentTrades.filter((t) => t.result === "flat").length;

  const rows = useMemo(() => {
    if (filter === "all") return recentTrades;
    return recentTrades.filter((t) => t.result === filter);
  }, [filter, recentTrades]);

  const filters: { id: Filter; label: string; count: number }[] = [
    { id: "all", label: "Últimas 10", count: recentTrades.length },
    { id: "win", label: "Ganadas", count: wins },
    { id: "loss", label: "Perdidas", count: losses },
    { id: "flat", label: "Neutras", count: flats },
  ];

  return (
    <section
      className="station-panel w-full min-w-0 motion-safe:animate-rise"
      style={{ animationDelay: "280ms" }}
      aria-label="Apuestas cerradas ganadas y perdidas"
    >
      <div className="shrink-0 border-b border-ink/8 px-4 py-3 sm:px-5 dark:border-white/8">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div className="flex min-w-0 items-start gap-3">
            <IconBadge icon={ListChecks} className="mt-0.5" />
            <div>
              <p className="label-mono m-0 mb-1">Historial</p>
              <h2 className="section-title">
                Redeems cerrados
              </h2>
              <p className="plain m-0 mt-1.5">
                Cada fila es un cierre resuelto · misma cuenta que el marcador.
              </p>
            </div>
          </div>

          <div
            className="flex flex-wrap gap-px overflow-hidden border border-ink/10 bg-ink/10 dark:border-white/10 dark:bg-white/10"
            role="tablist"
            aria-label="Filtrar por resultado"
          >
            {filters.map((item) => {
              const active = filter === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  onClick={() => setFilter(item.id)}
                  className={`px-2.5 py-1.5 text-sm font-semibold uppercase tracking-[0.12em] transition-colors ${
                    active
                      ? "bg-frost text-ink dark:bg-frost-dark dark:text-ink-inv"
                      : "bg-frost/60 text-muted hover:bg-frost/80 dark:bg-frost-dark/60 dark:text-muted-inv dark:hover:bg-frost-dark/80"
                  } ${
                    item.id === "win" && active
                      ? "text-edge dark:text-edge-dark"
                      : ""
                  } ${
                    item.id === "loss" && active
                      ? "text-warm dark:text-warm-dark"
                      : ""
                  }`}
                >
                  {item.label}
                  <span className="ml-1.5 tabular-nums opacity-70">
                    {item.count}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      </div>

      {rows.length === 0 ? (
        <p className="m-0 px-4 py-10 text-center plain text-sm sm:px-5">
          {trades.length === 0
            ? "Todavía no hay apuestas cerradas. Cuando se liquidan o sales, aparecen aquí."
            : filter === "win"
              ? "Ninguna ganada en este periodo."
              : filter === "loss"
                ? "Ninguna perdida en este periodo."
                : "Ninguna neutra en este periodo."}
        </p>
      ) : (
        <div>
          {/* Mobile cards */}
          <ul className="m-0 list-none divide-y divide-ink/8 p-0 md:hidden dark:divide-white/8">
            {rows.map((trade) => {
              const won = trade.result === "win";
              const lost = trade.result === "loss";
              return (
                <li
                  key={`${trade.market_id}-${trade.outcome}-${trade.closed_ts}`}
                  className="px-4 py-3"
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`text-sm font-semibold uppercase tracking-[0.12em] ${
                            won
                              ? "text-edge dark:text-edge-dark"
                              : lost
                                ? "text-warm dark:text-warm-dark"
                                : "text-muted dark:text-muted-inv"
                          }`}
                        >
                          {won ? "Ganada" : lost ? "Perdida" : "Neutra"}
                        </span>
                        <span className="text-sm font-semibold tracking-wide text-muted dark:text-muted-inv">
                          {formatOutcomeLabel(trade.outcome)}
                        </span>
                      </div>
                      <p className="m-0 mt-1 break-words text-sm font-medium">
                        {tradeHeadline(trade)}
                      </p>
                      <p className="plain m-0 mt-1 text-sm">
                        {formatDay(trade.day)} · {formatClosedAt(trade.closed_ts)}
                      </p>
                    </div>
                    <p
                      className={`m-0 shrink-0 font-tape text-xl tabular-nums ${
                        won
                          ? "text-edge dark:text-edge-dark"
                          : lost
                            ? "text-warm dark:text-warm-dark"
                            : "text-muted dark:text-muted-inv"
                      }`}
                    >
                      {formatUsd(trade.pnl)}
                    </p>
                  </div>
                </li>
              );
            })}
          </ul>

          {/* Desktop table */}
          <table className="hidden w-full min-w-[40rem] border-collapse text-left text-sm md:table">
            <thead className="bg-frost/60 dark:bg-frost-dark/60">
              <tr className="border-b border-ink/8 dark:border-white/8">
                {[
                  "Resultado",
                  "Mercado",
                  "Lado",
                  "Entrada",
                  "PnL",
                  "Cierre",
                ].map((h) => (
                  <th
                    key={h}
                    className="label-mono px-4 py-2.5 font-medium sm:px-5"
                  >
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((trade) => {
                const won = trade.result === "win";
                const lost = trade.result === "loss";
                return (
                  <tr
                    key={`${trade.market_id}-${trade.outcome}-${trade.closed_ts}`}
                    className="border-b border-ink/6 last:border-b-0 dark:border-white/6"
                  >
                    <td className="px-4 py-2.5 sm:px-5">
                      <span
                        className={`inline-flex items-center gap-1.5 text-sm font-semibold uppercase tracking-[0.1em] ${
                          won
                            ? "text-edge dark:text-edge-dark"
                            : lost
                              ? "text-warm dark:text-warm-dark"
                              : "text-muted dark:text-muted-inv"
                        }`}
                      >
                        <span
                          className={`h-1.5 w-1.5 ${
                            won
                              ? "bg-edge dark:bg-edge-dark"
                              : lost
                                ? "bg-warm dark:bg-warm-dark"
                                : "bg-muted dark:bg-muted-inv"
                          }`}
                          aria-hidden
                        />
                        {won ? "Ganada" : lost ? "Perdida" : "Neutra"}
                      </span>
                    </td>
                    <td className="max-w-[14rem] px-4 py-2.5 sm:px-5">
                      <p className="m-0 whitespace-normal break-words font-medium">
                        {tradeHeadline(trade)}
                      </p>
                      <p className="plain m-0 mt-0.5 truncate text-sm">
                        {formatDay(trade.day)}
                      </p>
                    </td>
                    <td className="px-4 py-2.5 tabular-nums sm:px-5">
                      {formatOutcomeLabel(trade.outcome)}
                    </td>
                    <td className="px-4 py-2.5 tabular-nums text-muted dark:text-muted-inv sm:px-5">
                      {formatCents(trade.entry_avg)}
                    </td>
                    <td
                      className={`px-4 py-2.5 font-semibold tabular-nums sm:px-5 ${
                        won
                          ? "text-edge dark:text-edge-dark"
                          : lost
                            ? "text-warm dark:text-warm-dark"
                            : "text-muted dark:text-muted-inv"
                      }`}
                    >
                      {formatUsd(trade.pnl)}
                    </td>
                    <td className="px-4 py-2.5 whitespace-nowrap tabular-nums text-muted dark:text-muted-inv sm:px-5">
                      {formatClosedAt(trade.closed_ts)}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
