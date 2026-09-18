import { useMemo, useState } from "react";
import { ChevronLeft, ChevronRight, ExternalLink, ListChecks } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import { useGammaMarketMeta } from "@/hooks/useGammaMarketMeta";
import { polymarketEventHref } from "@/lib/polymarketLinks";
import { closedTradeEventLabel } from "@/lib/tradeLabels";
import type { PaperClosedTrade } from "@/lib/types";

const PAGE_SIZE = 10;

function formatCents(price: number): string {
  return `${Math.round(price * 100)}¢`;
}

function TradeMarketLink({
  trade,
  href,
  image,
}: {
  trade: PaperClosedTrade;
  href: string | null;
  image: string | null | undefined;
}) {
  const label = closedTradeEventLabel(trade);
  return (
    <div className="flex min-w-0 items-center gap-2.5">
      {image ? (
        <img
          src={image}
          alt=""
          width={24}
          height={24}
          loading="lazy"
          className="h-6 w-6 shrink-0 border border-ink/10 object-cover dark:border-white/10"
        />
      ) : (
        <span
          className="h-6 w-6 shrink-0 border border-ink/10 bg-ink/5 dark:border-white/10 dark:bg-white/5"
          aria-hidden
        />
      )}
      {href ? (
        <a
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          title={trade.title}
          aria-label={`Abrir mercado: ${label} (nueva pestaña)`}
          className="inline-flex min-w-0 items-center gap-1 underline decoration-current/25 underline-offset-2 hover:decoration-current focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark"
        >
          <span className="truncate">{label}</span>
          <ExternalLink size={11} strokeWidth={2} className="icon-muted shrink-0" aria-hidden />
        </a>
      ) : (
        <span className="truncate" title={trade.title}>
          {label}
        </span>
      )}
    </div>
  );
}

export function ClosedTradesTable({ trades }: { trades: PaperClosedTrade[] }) {
  const sorted = useMemo(
    () =>
      [...trades].sort(
        (a, b) => new Date(b.closed_at).getTime() - new Date(a.closed_at).getTime(),
      ),
    [trades],
  );

  const totalPages = Math.max(1, Math.ceil(sorted.length / PAGE_SIZE) || 1);
  const [page, setPage] = useState(0);
  // Keep the page in range when the trade list shrinks (reset/refresh).
  const safePage = Math.min(page, totalPages - 1);
  if (safePage !== page) setPage(safePage);

  const pageTrades = useMemo(() => {
    const start = safePage * PAGE_SIZE;
    return sorted.slice(start, start + PAGE_SIZE);
  }, [sorted, safePage]);

  const metaByMarket = useGammaMarketMeta(pageTrades.map((t) => t.market_id));

  const total = sorted.length;
  const rangeStart = total === 0 ? 0 : safePage * PAGE_SIZE + 1;
  const rangeEnd = Math.min((safePage + 1) * PAGE_SIZE, total);
  const canPrev = safePage > 0;
  const canNext = safePage < totalPages - 1 && total > 0;

  const navBtn =
    "inline-flex min-h-11 min-w-11 cursor-pointer items-center justify-center border border-ink/12 bg-transparent text-ink transition-colors duration-150 hover:bg-cold/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent dark:border-white/12 dark:text-ink-inv dark:hover:bg-cold-dark/10 dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark dark:disabled:hover:bg-transparent";

  return (
    <section
      className="station-panel w-full min-w-0 overflow-hidden motion-safe:animate-rise"
      style={{ animationDelay: "280ms" }}
      aria-label="Apuestas cerradas ganadas y perdidas"
    >
      <div className="border-b border-ink/8 px-4 py-3 sm:px-5 dark:border-white/8">
        <div className="flex min-w-0 items-start gap-3">
          <IconBadge icon={ListChecks} className="mt-0.5" />
          <div className="min-w-0">
            <p className="label-mono m-0 mb-1">Historial</p>
            <h2 className="section-title">Redeems cerrados</h2>
            <p className="plain m-0 mt-1.5">
              Apuestas meteorológicas liquidadas o cerradas, de 10 en 10.
            </p>
          </div>
        </div>
      </div>

      {total === 0 ? (
        <p className="plain m-0 px-4 py-10 text-center text-sm sm:px-5">
          Todavía no hay apuestas cerradas.
        </p>
      ) : (
        <>
          {/* Mobile / narrow: stacked cards — no forced horizontal scroll. */}
          <ul className="m-0 list-none divide-y divide-ink/8 p-0 md:hidden dark:divide-white/8">
            {pageTrades.map((trade, i) => {
              const pnl = Number(trade.pnl);
              const win = pnl >= 0;
              const shares = Number(trade.shares);
              const entry = Number(trade.entry_average);
              const invested = shares * entry;
              const meta = metaByMarket[trade.market_id];
              const href = polymarketEventHref(meta?.eventSlug, meta?.slug);
              return (
                <li
                  key={trade.trade_id}
                  style={{
                    animationDelay: `${320 + i * 45}ms`,
                    boxShadow: `inset 3px 0 0 0 ${win ? "var(--color-edge)" : "var(--color-warm)"}`,
                  }}
                  className="station-row motion-safe:animate-rise px-4 py-3.5 sm:px-5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
                    <span
                      className={`font-semibold ${
                        win ? "text-edge dark:text-edge-dark" : "text-warm dark:text-warm-dark"
                      }`}
                    >
                      {win ? "Ganada" : "Perdida"}
                    </span>
                    <span
                      className={`font-tape tabular-nums ${
                        win ? "text-edge dark:text-edge-dark" : "text-warm dark:text-warm-dark"
                      }`}
                    >
                      {win ? "+" : ""}${pnl.toFixed(2)}
                    </span>
                  </div>
                  <div className="mt-2 min-w-0">
                    <TradeMarketLink trade={trade} href={href} image={meta?.image} />
                  </div>
                  <dl className="meta m-0 mt-2.5 grid grid-cols-2 gap-x-3 gap-y-1 tabular-nums">
                    <div>
                      <dt className="sr-only">Lado</dt>
                      <dd className="m-0">Lado {trade.outcome}</dd>
                    </div>
                    <div>
                      <dt className="sr-only">Apostado</dt>
                      <dd className="m-0">${invested.toFixed(2)}</dd>
                    </div>
                    <div>
                      <dt className="sr-only">Entrada</dt>
                      <dd className="m-0">Entrada {formatCents(entry)}</dd>
                    </div>
                    <div>
                      <dt className="sr-only">Cierre</dt>
                      <dd className="m-0">
                        {new Date(trade.closed_at).toLocaleString("es-MX", {
                          dateStyle: "short",
                          timeStyle: "short",
                        })}
                      </dd>
                    </div>
                  </dl>
                </li>
              );
            })}
          </ul>

          {/* Desktop / tablet landscape: full table. */}
          <div className="hidden overflow-x-auto md:block">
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
                {pageTrades.map((trade, i) => {
                  const pnl = Number(trade.pnl);
                  const win = pnl >= 0;
                  const shares = Number(trade.shares);
                  const entry = Number(trade.entry_average);
                  const invested = shares * entry;
                  const meta = metaByMarket[trade.market_id];
                  const href = polymarketEventHref(meta?.eventSlug, meta?.slug);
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
                      <td className="max-w-md px-4 py-3 font-medium sm:px-5">
                        <TradeMarketLink trade={trade} href={href} image={meta?.image} />
                      </td>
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
            </table>
          </div>
        </>
      )}

      {total > 0 ? (
        <nav
          className="flex flex-wrap items-center justify-between gap-3 border-t border-ink/8 px-4 py-3 sm:px-5 dark:border-white/8"
          aria-label="Paginación del historial de redeems"
        >
          <p
            className="meta m-0 tabular-nums"
            role="status"
            aria-atomic="true"
            aria-live="polite"
          >
            {rangeStart}–{rangeEnd} de {total.toLocaleString("es-MX")}
            <span className="mx-1.5" aria-hidden>
              ·
            </span>
            Página {safePage + 1} de {totalPages}
          </p>

          <div className="flex items-center gap-2">
            <button
              type="button"
              className={navBtn}
              disabled={!canPrev}
              aria-label="Página anterior"
              onClick={() => setPage((p) => Math.max(0, p - 1))}
            >
              <ChevronLeft size={18} strokeWidth={2} aria-hidden />
            </button>
            <button
              type="button"
              className={navBtn}
              disabled={!canNext}
              aria-label="Página siguiente"
              onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}
            >
              <ChevronRight size={18} strokeWidth={2} aria-hidden />
            </button>
          </div>
        </nav>
      ) : null}
    </section>
  );
}
