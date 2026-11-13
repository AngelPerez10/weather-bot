import { useMemo } from "react";
import { ExternalLink } from "lucide-react";
import { useGammaMarketMeta } from "@/hooks/useGammaMarketMeta";
import { useNow } from "@/hooks/useNow";
import { formatCityLocalTime } from "@/lib/localTime";
import { polymarketEventHref } from "@/lib/polymarketLinks";
import { confidenceStep, signalForMarket } from "@/lib/reasons";
import type { PaperAccount, PaperPosition, PaperSignal } from "@/lib/types";

function formatUsd(n: number, signed = false): string {
  const sign = signed ? (n >= 0 ? "+" : "−") : n < 0 ? "−" : "";
  const abs = Math.abs(n);
  if (abs >= 10_000) return `${sign}$${(abs / 1000).toFixed(1)}k`;
  if (abs >= 1000) return `${sign}$${(abs / 1000).toFixed(2)}k`;
  return `${sign}$${abs.toFixed(2)}`;
}

function formatDay(day: string): string {
  if (!day) return "";
  const parsed = new Date(`${day}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return day;
  return parsed.toLocaleDateString("es-MX", { day: "numeric", month: "short" });
}

function formatDuration(openedAt: string): string {
  const seconds = Math.max(0, Math.floor((Date.now() - new Date(openedAt).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  const hours = Math.floor(seconds / 3600);
  return `${hours}h ${Math.floor((seconds % 3600) / 60)}m`;
}

/**
 * A plain-language read on where the exit order stands. The old copy
 * ("profundidad", "cola delante 65.00") assumed the reader already knew
 * order-book mechanics; this assumes nothing beyond "the bot is trying to
 * cash out at the best price it can get".
 */
function exitStatusLabel(status?: string): string {
  switch (status) {
    case "confirming_entry":
      return "Confirmando la apuesta";
    case "waiting_fresh_book":
      return "Actualizando precios";
    case "waiting_full_depth_0.99":
      return "Buscando compradores";
    case "executable_0.99":
      return "Lista para cobrar";
    case "waiting_buyer_0.99":
      return "Esperando comprador";
    default:
      return "Buscando el mejor precio";
  }
}

/**
 * Open paper bets as perforated slips, sorted by soonest market day.
 * The stub shows the available evaluated signal; order-book mechanics stay
 * in the opt-in technical disclosure.
 */
export function PositionsPanel({
  positions,
  account,
  signals = [],
  timezoneByMarketId = {},
}: {
  positions: PaperPosition[];
  account: PaperAccount | null;
  /** Live weather reads keyed indirectly via market_id (desk evaluation). */
  signals?: PaperSignal[];
  /** IANA zones keyed by market_id (from discovery resolution_spec). */
  timezoneByMarketId?: Record<string, string | null | undefined>;
}) {
  const ordered = useMemo(
    () =>
      [...positions].sort((a, b) => {
        const byDay = (a.target_date || "").localeCompare(b.target_date || "");
        if (byDay !== 0) return byDay;
        return a.city.localeCompare(b.city, "es");
      }),
    [positions],
  );

  const metaByMarket = useGammaMarketMeta(ordered.map((p) => p.market_id));
  const now = useNow();

  const deployed = Number(account?.deployed ?? 0);

  return (
    <section
      className="boleto-positions desk-panel-h flex w-full min-w-0 flex-col overflow-hidden motion-safe:animate-rise"
      style={{ animationDelay: "240ms" }}
      aria-label="Posiciones abiertas"
    >
      <div className="boleto-positions-heading">
        <h2 className="font-display m-0 text-[24px] font-bold uppercase">Apuestas abiertas</h2>
        <p className="boleto-heading-meta">{ordered.length} abiertas · {formatUsd(deployed)} en juego</p>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        {ordered.length === 0 ? (
          <div className="boleto-slips">
            <article className="slip slip-empty">
              <div className="body">
                <p className="plain m-0">Ninguna posición abierta. El motor espera evidencia meteorológica y edge suficiente.</p>
              </div>
              <aside className="stub">
                <span className="k">Por qué entró</span>
                <span className="v">—</span>
                <span className="folio-n">Nº ——————</span>
              </aside>
            </article>
          </div>
        ) : (
          <ul className="boleto-slips">
            {ordered.map((position, i) => {
              const paid = Number(position.cost_basis);
              const shares = Number(position.shares);
              const entry = Number(position.average_entry);
              // "Si acierta" as a range, not a promise: the high end is a
              // clean settlement at $1.00; the low end is the bot selling to
              // its resting exit bid (~0.99) before resolution, which is what
              // usually happens once the outcome is physically sealed. The
              // 0.99 leg also pays the taker-fee curve 0.05*p*(1-p)/share.
              const exitLeg = Number(position.exit_order_price ?? 0.99);
              const profitBest = Math.max(0, shares * 1 - paid);
              const profitTypical = Math.max(
                0,
                shares * exitLeg - 0.05 * exitLeg * (1 - exitLeg) * shares - paid,
              );
              const cents = Math.round(entry * 100);
              const yes = position.outcome === "Yes";
              const bestBid = position.best_bid == null ? null : Number(position.best_bid);
              const bestAsk = position.best_ask == null ? null : Number(position.best_ask);
              const exitPrice = Number(position.exit_order_price ?? 0.99);
              const exitDepth = Number(position.exit_bid_depth ?? 0);
              const queueAhead = Number(position.exit_queue_ahead_shares ?? 0);
              const readyPct =
                bestBid == null ? null : Math.round(Math.max(0, Math.min(100, (bestBid / exitPrice) * 100)));
              // The backend marks to the best bid: what a forced sale would
              // fetch RIGHT NOW. On these thin books the only bid is often a
              // bargain-hunter at 0.50 while sellers still ask 0.96 -- an air
              // pocket, not a repricing (Miami 2026-09-14: "-$12" on a bet
              // the sellers valued at 0.96). The headline number is therefore
              // the market's real opinion -- the midpoint when both sides
              // exist -- and the forced-sale figure is shown as a secondary
              // "si vendieras ahora" only when it differs materially.
              const forcedPnl = Number(position.unrealized_pnl);
              const fairMark =
                bestBid != null && bestAsk != null
                  ? (bestBid + bestAsk) / 2
                  : bestBid ?? bestAsk ?? Number(position.mark_price);
              const pnl = shares * fairMark - paid;
              const airPocket =
                bestBid != null && bestAsk != null && bestAsk - bestBid >= 0.15;
              const meta = metaByMarket[position.market_id];
              const href = polymarketEventHref(meta?.eventSlug, meta?.slug);
              const localTime = formatCityLocalTime(
                timezoneByMarketId[position.market_id],
                now,
              );
              const weather = signalForMarket(signals, position.market_id, yes ? "Yes" : "No");
              const reading = weather
                ? `${Number(weather.observed_extreme).toFixed(
                    Number.isInteger(Number(weather.observed_extreme)) ? 0 : 1,
                  )}°${weather.observed_unit || ""}`
                : null;
              const station =
                weather?.station_id || position.station_id || null;

              return (
                <li key={position.position_id}>
                  <article
                    className="slip motion-safe:animate-rise"
                    style={{ animationDelay: `${200 + i * 35}ms` }}
                    aria-label={`Apuesta ${yes ? "SÍ" : "NO"} · ${position.city || "Ciudad"}`}
                  >
                    <div className="body">
                      <div className="l1">
                        <span className={`side ${yes ? "si" : "no"}`}>{yes ? "SÍ" : "NO"}</span>
                        <span className="city">{position.city || "Ciudad"}</span>
                        {localTime ? (
                          <span className="when" title={`Hora local (${timezoneByMarketId[position.market_id]})`}>
                            {localTime.label}
                          </span>
                        ) : null}
                        {position.target_date ? <span className="when">{formatDay(position.target_date)}</span> : null}
                        <p
                          className={`pnl ${pnl > 0 ? "text-win" : pnl < 0 ? "text-loss" : "text-muted"}`}
                          title="Valor de mercado ahora (punto medio entre comprador y vendedor) menos lo pagado"
                        >
                          {formatUsd(pnl, true)}
                        </p>
                      </div>
                      {href ? (
                        <a href={href} target="_blank" rel="noreferrer" title={position.title} className="q slip-link">
                          <span className="truncate">{position.title}</span>
                          <ExternalLink size={11} strokeWidth={2} className="shrink-0" aria-hidden />
                        </a>
                      ) : (
                        <p className="q" title={position.title}>{position.title}</p>
                      )}
                      {airPocket ? (
                        <p
                          className="pocket"
                          title="Hay un hueco entre lo que ofrece el único comprador y lo que piden los vendedores. Vender ahora regalaría la apuesta; el bot no vende en un hueco así (el stop exige que también bajen los vendedores)."
                        >
                          Hueco de liquidez: comprador lejos ({bestBid == null ? "—" : `${Math.round(bestBid * 100)}¢`}),
                          vendedores firmes ({bestAsk == null ? "—" : `${Math.round(bestAsk * 100)}¢`}). Si vendieras ahora:{" "}
                          <span className="font-mono text-loss">{formatUsd(forcedPnl, true)}</span> — el bot aguanta.
                        </p>
                      ) : null}
                      <div className="l2">
                        <span>Arriesgó <b>{formatUsd(paid)}</b></span>
                        <span title="Rango entre vender al 0.99 antes de que resuelva y liquidar a $1.00">
                          Si acierta{" "}
                          <b className="text-win">
                            {formatUsd(profitTypical, true) === formatUsd(profitBest, true)
                              ? formatUsd(profitBest, true)
                              : `${formatUsd(profitTypical, true)} – ${formatUsd(profitBest)}`}
                          </b>
                        </span>
                        <span className="ready">
                          <span className="bar" aria-hidden>
                            {readyPct == null ? null : <i style={{ width: `${readyPct}%` }} />}
                          </span>
                          {readyPct == null ? "sin libro" : `${readyPct}% listo`}
                        </span>
                      </div>
                      <details>
                        <summary>Detalles técnicos</summary>
                        <div className="tech">
                          <span>Estado {exitStatusLabel(position.exit_status)}</span>
                          <span>Abierta hace {formatDuration(position.opened_at)}</span>
                          <span title="Extremo del día que usa la fuente contractual de resolución">
                            Temp. estación {reading ?? "—"}{station ? ` · ${station}` : ""}
                          </span>
                          <span>Comprador {bestBid == null ? "—" : `${Math.round(bestBid * 100)}¢`}</span>
                          <span>Vendedor {bestAsk == null ? "—" : `${Math.round(bestAsk * 100)}¢`}</span>
                          <span>Precio de compra {cents}¢</span>
                          <span>Acciones compradas {shares.toFixed(2)}</span>
                          <span>Precio de salida {Math.round(exitPrice * 100)}¢</span>
                          <span>Profundidad de compra {exitDepth.toFixed(2)}</span>
                          <span>Cola delante {queueAhead.toFixed(2)}</span>
                        </div>
                      </details>
                    </div>
                    <aside className="stub">
                      <span className="k">Por qué entró</span>
                      {weather ? (
                        <>
                          <span className="v">Lectura {reading} en {station || "—"}</span>
                          <span className={`conf c-${confidenceStep(weather.model_probability)}`}>
                            <i aria-hidden />
                            Confianza {Number.isFinite(Number(weather.model_probability)) ? `${(Number(weather.model_probability) * 100).toFixed(1)}%` : "—"}
                          </span>
                          {Number(weather.net_edge) > 0 ? (
                            <span className="v">Margen <span className="font-mono">+{(Number(weather.net_edge) * 100).toFixed(1)}¢</span></span>
                          ) : null}
                        </>
                      ) : <span className="v">Sin señal evaluada</span>}
                      <span className="folio-n">Nº {position.market_id}</span>
                    </aside>
                  </article>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </section>
  );
}
