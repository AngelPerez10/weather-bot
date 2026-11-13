import { useMemo } from "react";
import { ExternalLink, Plus } from "lucide-react";
import { contractDegree, laneOf } from "@/components/WeatherMarketsPanel";
import { useGammaMarketMeta } from "@/hooks/useGammaMarketMeta";
import { useNow } from "@/hooks/useNow";
import { formatCityLocalTime } from "@/lib/localTime";
import { polymarketMarketHref } from "@/lib/polymarketLinks";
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
 * Receipt-style paper bets, sorted by soonest market day. Prices and P&L
 * retain the existing calculations; book details remain opt-in.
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
      className="boleto-positions receipt-panel flex w-full min-w-0 flex-col overflow-hidden"
      aria-labelledby="open-bets-title"
    >
      <div className="boleto-positions-heading">
        <h2 id="open-bets-title" className="font-display m-0 text-[24px] font-bold uppercase">Apuestas abiertas</h2>
        <p className="boleto-heading-meta">{ordered.length} abiertas · {formatUsd(deployed)} en juego</p>
      </div>

      <div className="receipt-scroll">
        {ordered.length === 0 ? (
          <div className="receipt-list">
            <article className="bet-receipt receipt-empty">
              <header className="receipt-masthead">
                <span>Weather Bot <small>Paper / shadow</small></span>
              </header>
              <p>Ninguna posición abierta. El motor espera evidencia meteorológica y edge suficiente.</p>
              <span className="receipt-empty-note">Dinero real bloqueado</span>
            </article>
          </div>
        ) : (
          <ul className="receipt-list">
            {ordered.map((position) => {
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
              const href = polymarketMarketHref(meta?.eventSlug, meta?.slug);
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
              const kind = laneOf(position.title) === "min" ? "Mínima" : "Máxima";
              const selectionContext = /\bbetween\b/i.test(position.title) ? `${kind} entre` : kind;
              const threshold = /\bor (?:below|lower|less)\b/i.test(position.title)
                ? "o menos"
                : /\bor (?:higher|above|more)\b/i.test(position.title) ? "o más" : "";

              return (
                <li key={position.position_id}>
                  <article
                    className="bet-receipt"
                    aria-label={`Apuesta ${yes ? "SÍ" : "NO"} · ${position.city || "Ciudad"}`}
                  >
                    <header className="receipt-masthead">
                      <span>Weather Bot <small>Paper / shadow</small></span>
                      <span className="receipt-folio">Nº {position.market_id}</span>
                    </header>
                    <div className="receipt-event">
                      {meta?.image ? (
                        <img src={meta.image} alt="" width={38} height={38} loading="lazy" decoding="async" className="receipt-image" />
                      ) : null}
                      <div className="receipt-event-copy">
                        <h3>{position.city || "Ciudad"}</h3>
                        <p>{kind}{station ? ` · ${station}` : ""}{position.target_date ? ` · ${formatDay(position.target_date)}` : ""}</p>
                      </div>
                        <p
                          className={`receipt-pnl ${pnl > 0 ? "text-win" : pnl < 0 ? "text-loss" : "text-muted"}`}
                          title="Valor de mercado ahora (punto medio entre comprador y vendedor) menos lo pagado"
                        >
                          {formatUsd(pnl, true)}
                          <small>P&amp;L actual</small>
                        </p>
                    </div>
                    <div className="receipt-selection">
                      <div className="receipt-selection-label">
                        <span className={`side ${yes ? "si" : "no"}`}>{yes ? "SÍ" : "NO"}</span>
                        <span>{selectionContext}</span>
                      </div>
                      <strong>{contractDegree(position.title)}</strong>
                      {threshold ? <span className="receipt-threshold">{threshold}</span> : null}
                      <p>Precio de compra <b>{cents}¢</b></p>
                    </div>
                      {href ? (
                        <a href={href} target="_blank" rel="noopener noreferrer" aria-label={`Abrir apuesta en Polymarket: ${position.title} · ${yes ? "SÍ" : "NO"} (nueva pestaña)`} className="receipt-question">
                          <span>{position.title}</span>
                          <ExternalLink size={15} strokeWidth={1.8} className="shrink-0" aria-hidden />
                        </a>
                      ) : (
                        <p className="receipt-question">{position.title}</p>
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
                      <div className="receipt-money">
                        <div><span>Arriesgó</span><b>{formatUsd(paid)}</b></div>
                        <div title="Rango entre vender al 0.99 antes de que resuelva y liquidar a $1.00">
                          <span>Ganancia si acierta</span>
                          <b className="text-win">
                            {formatUsd(profitTypical, true) === formatUsd(profitBest, true)
                              ? formatUsd(profitBest, true)
                              : `${formatUsd(profitTypical, true)} – ${formatUsd(profitBest)}`}
                          </b>
                          <small>Venta a {Math.round(exitLeg * 100)}¢ / liquidación a $1</small>
                        </div>
                      </div>
                      <div className="receipt-status" data-ready={position.exit_status === "executable_0.99"}>
                        <span className="receipt-status-dot" aria-hidden />
                        <span className="receipt-status-text" key={position.exit_status} aria-live="polite">{exitStatusLabel(position.exit_status)}</span>
                        <span className="receipt-ready">{readyPct == null ? "sin libro" : `${readyPct}% listo`}</span>
                      </div>
                      <aside className="receipt-reason">
                        <h4>Por qué entró</h4>
                        {weather ? (
                          <>
                            <p>Lectura {reading} en {station || "—"}</p>
                            <span className={`conf c-${confidenceStep(weather.model_probability)}`}>
                              <i aria-hidden />
                              Confianza {Number.isFinite(Number(weather.model_probability)) ? `${(Number(weather.model_probability) * 100).toFixed(1)}%` : "—"}
                            </span>
                            {Number(weather.net_edge) > 0 ? (
                              <span className="receipt-edge">Margen <b>+{(Number(weather.net_edge) * 100).toFixed(1)}¢</b></span>
                            ) : null}
                          </>
                        ) : <p>Sin señal evaluada</p>}
                      </aside>
                      <details className="receipt-details">
                        <summary>Detalles técnicos <Plus size={14} strokeWidth={1.5} aria-hidden /></summary>
                        <div className="receipt-tech">
                          <span>Estado {exitStatusLabel(position.exit_status)}</span>
                          <span>Abierta hace {formatDuration(position.opened_at)}</span>
                          {localTime ? <span>Hora local {localTime.label} ({timezoneByMarketId[position.market_id]})</span> : null}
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
