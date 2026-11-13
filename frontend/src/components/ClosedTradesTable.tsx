import { useMemo, useState } from "react";
import { ChevronLeft, ChevronRight, ExternalLink } from "lucide-react";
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
          className="h-6 w-6 shrink-0 border border-t2 object-cover"
        />
      ) : (
        <span
          className="h-6 w-6 shrink-0 border border-t2 bg-ink/5"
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
          className="inline-flex min-w-0 items-center gap-1 underline decoration-current/25 underline-offset-2  focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-t6 focus-visible:ring-offset-2 focus-visible:ring-offset-t0"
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

  const navBtn = "boleto-button";

  return (
    <section className="boleto-panel boleto-history" aria-label="Apuestas cerradas ganadas y perdidas">
      <header className="boleto-panel-heading">
        <h2 className="section-title">Talones cobrados</h2>
        <p className="plain m-0 mt-1.5">Apuestas meteorológicas liquidadas o cerradas, de 10 en 10.</p>
      </header>
      {total === 0 ? (
        <div className="boleto-slips">
          <article className="slip slip-empty">
            <div className="body">
              <p className="plain m-0">Todavía no hay apuestas cerradas.</p>
            </div>
            <aside className="stub">
              <span className="k"><span className="torn" aria-hidden /> Talón cobrado</span>
              <span className="v">—</span>
              <span className="folio-n">Nº ——————</span>
            </aside>
          </article>
        </div>
      ) : (
        <>
          <ul className="m-0 list-none divide-y divide-t2 p-0 md:hidden">
            {pageTrades.map((trade) => {
              const pnl = Number(trade.pnl);
              const win = pnl >= 0;
              const shares = Number(trade.shares);
              const entry = Number(trade.entry_average);
              const invested = shares * entry;
              const meta = metaByMarket[trade.market_id];
              const href = polymarketEventHref(meta?.eventSlug, meta?.slug);
              return (
                <li key={trade.trade_id} className="boleto-row px-4 py-3.5 sm:px-5">
                  <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
                    <span className={`font-semibold ${win ? "text-t6" : "text-serial"}`}>
                      {win ? <><span className="torn" aria-hidden /> Ganada</> : "Perdida"}
                    </span>
                    <span className={`font-mono tabular-nums ${win ? "text-t6" : "text-serial"}`}>
                      {win ? "+" : ""}${pnl.toFixed(2)}
                    </span>
                  </div>
                  <div className="mt-2 min-w-0"><TradeMarketLink trade={trade} href={href} image={meta?.image} /></div>
                  <dl className="meta m-0 mt-2.5 grid grid-cols-2 gap-x-3 gap-y-1 font-mono tabular-nums">
                    <div><dt className="sr-only">Lado</dt><dd className="m-0">Lado {trade.outcome}</dd></div>
                    <div><dt className="sr-only">Apostado</dt><dd className="m-0">${invested.toFixed(2)}</dd></div>
                    <div><dt className="sr-only">Entrada</dt><dd className="m-0">Entrada {formatCents(entry)}</dd></div>
                    <div>
                      <dt className="sr-only">Cierre</dt>
                      <dd className="m-0">{new Date(trade.closed_at).toLocaleString("es-MX", { dateStyle: "short", timeStyle: "short" })}</dd>
                    </div>
                  </dl>
                </li>
              );
            })}
          </ul>
          <div className="hidden overflow-x-auto md:block">
            <table className="w-full min-w-[48rem] border-collapse text-left text-sm">
              <thead>
                <tr>{["Resultado", "Mercado", "Lado", "Apostado", "Entrada", "P&L", "Cierre"].map((heading) => (
                  <th key={heading} scope="col">{heading}</th>
                ))}</tr>
              </thead>
              <tbody>
                {pageTrades.map((trade) => {
                  const pnl = Number(trade.pnl);
                  const win = pnl >= 0;
                  const shares = Number(trade.shares);
                  const entry = Number(trade.entry_average);
                  const invested = shares * entry;
                  const meta = metaByMarket[trade.market_id];
                  const href = polymarketEventHref(meta?.eventSlug, meta?.slug);
                  return (
                    <tr key={trade.trade_id} className="boleto-row">
                      <td className={`font-semibold ${win ? "text-t6" : "text-serial"}`}>
                        {win ? <><span className="torn" aria-hidden /> Ganada</> : "Perdida"}
                      </td>
                      <td className="max-w-md font-medium"><TradeMarketLink trade={trade} href={href} image={meta?.image} /></td>
                      <td>{trade.outcome}</td>
                      <td className="font-mono" title={`${shares.toFixed(2)} acciones`}>${invested.toFixed(2)}</td>
                      <td className="font-mono">{formatCents(entry)}</td>
                      <td className={`font-mono font-semibold ${win ? "text-t6" : "text-serial"}`}>{win ? "+" : ""}${pnl.toFixed(2)}</td>
                      <td className="font-mono">{new Date(trade.closed_at).toLocaleString("es-MX")}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
      {total > 0 ? (
        <nav className="pager" aria-label="Paginación del historial de redeems">
          <p className="m-0 font-mono tabular-nums" role="status" aria-atomic="true" aria-live="polite">
            {rangeStart}–{rangeEnd} de {total.toLocaleString("es-MX")}
            <span className="mx-1.5" aria-hidden>·</span>
            Página {safePage + 1} de {totalPages}
          </p>
          <div className="flex items-center gap-2">
            <button type="button" className={navBtn} disabled={!canPrev} aria-label="Página anterior" onClick={() => setPage((p) => Math.max(0, p - 1))}>
              <ChevronLeft size={18} strokeWidth={2} aria-hidden />
            </button>
            <button type="button" className={navBtn} disabled={!canNext} aria-label="Página siguiente" onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}>
              <ChevronRight size={18} strokeWidth={2} aria-hidden />
            </button>
          </div>
        </nav>
      ) : null}
    </section>
  );
}
