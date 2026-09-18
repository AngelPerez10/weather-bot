import { useMemo } from "react";
import { BriefcaseBusiness, ExternalLink } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import { useGammaMarketMeta } from "@/hooks/useGammaMarketMeta";
import { useNow } from "@/hooks/useNow";
import { formatCityLocalTime } from "@/lib/localTime";
import { polymarketEventHref } from "@/lib/polymarketLinks";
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
 * Open paper bets — written for someone who has never used Polymarket and
 * doesn't know what the bot does. Every card leads with a plain sentence
 * ("el bot apuesta a que SÍ/NO"), the money in and the money possible, and
 * the order-book jargon (comprador/vendedor/profundidad/cola) is folded
 * into an opt-in "detalles técnicos" disclosure instead of always on screen.
 * Sorted by soonest market day.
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

  // Prefer the "No" leg when both exist — same rule as the stations panel.
  const signalByMarket = useMemo(() => {
    const map = new Map<string, PaperSignal>();
    for (const signal of signals) {
      const existing = map.get(signal.market_id);
      if (!existing || (existing.outcome !== "No" && signal.outcome === "No")) {
        map.set(signal.market_id, signal);
      }
    }
    return map;
  }, [signals]);

  const metaByMarket = useGammaMarketMeta(ordered.map((p) => p.market_id));
  const now = useNow();

  const deployed = Number(account?.deployed ?? 0);

  return (
    <section
      className="station-panel desk-panel-h flex w-full min-w-0 flex-col overflow-hidden motion-safe:animate-rise"
      style={{ animationDelay: "240ms" }}
      aria-label="Posiciones abiertas"
    >
      <div className="shrink-0 border-b border-ink/8 px-4 py-3 sm:px-5 dark:border-white/8">
        <div className="flex items-start gap-3">
          <IconBadge icon={BriefcaseBusiness} className="mt-0.5" />
          <div>
            <p className="label-mono m-0 mb-1">Posiciones paper</p>
            <h2 className="section-title">Todas las apuestas abiertas</h2>
            <p className="plain mt-2 m-0">Apuestas de prueba abiertas ahora mismo.</p>
          </div>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        <div className="sticky top-0 z-10 flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 border-b border-ink/6 bg-frost/90 px-4 py-2.5 backdrop-blur-sm sm:px-5 dark:border-white/6 dark:bg-frost-dark/90">
          <p className="label-mono m-0">Abiertas ahora</p>
          <p className="m-0 text-sm tabular-nums text-muted dark:text-muted-inv">
            {ordered.length} · {formatUsd(deployed)} en juego
          </p>
        </div>

        {ordered.length === 0 ? (
          <p className="m-0 px-4 py-8 text-center plain text-sm sm:px-5">
            Ninguna posición abierta. El motor espera evidencia meteorológica y edge suficiente.
          </p>
        ) : (
          <ul className="m-0 list-none divide-y divide-ink/8 p-0 dark:divide-white/8">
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
              const weather = signalByMarket.get(position.market_id);
              const reading = weather
                ? `${Number(weather.observed_extreme).toFixed(
                    Number.isInteger(Number(weather.observed_extreme)) ? 0 : 1,
                  )}°${weather.observed_unit || ""}`
                : null;
              const station =
                weather?.station_id || position.station_id || null;

              return (
                <li
                  key={position.position_id}
                  className="station-row bg-frost/80 px-4 py-3 motion-safe:animate-rise sm:px-5 dark:bg-frost-dark/80"
                  style={{ animationDelay: `${200 + i * 35}ms` }}
                >
                  {/* One scan line: what it is, how it's doing right now. */}
                  <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
                    <div className="flex min-w-0 items-center gap-2">
                      <span
                        className={`inline-flex shrink-0 items-center rounded px-1.5 py-0.5 text-xs font-semibold tracking-wide ${
                          yes
                            ? "bg-edge/15 text-edge dark:bg-edge-dark/20 dark:text-edge-dark"
                            : "bg-warm/15 text-warm dark:bg-warm-dark/20 dark:text-warm-dark"
                        }`}
                      >
                        {yes ? "SÍ" : "NO"}
                      </span>
                      <span className="truncate font-tape text-base leading-tight">
                        {position.city || "Ciudad"}
                      </span>
                      {localTime ? (
                        <span
                          className="shrink-0 text-xs tabular-nums text-muted dark:text-muted-inv"
                          title={`Hora local (${timezoneByMarketId[position.market_id]})`}
                        >
                          {localTime.label}
                        </span>
                      ) : null}
                      {position.target_date ? (
                        <span className="shrink-0 text-xs tabular-nums text-muted dark:text-muted-inv">
                          {formatDay(position.target_date)}
                        </span>
                      ) : null}
                    </div>
                    <p
                      className={`m-0 shrink-0 font-tape text-base tabular-nums ${
                        pnl > 0
                          ? "text-edge dark:text-edge-dark"
                          : pnl < 0
                            ? "text-warm dark:text-warm-dark"
                            : "text-muted dark:text-muted-inv"
                      }`}
                      title="Valor de mercado ahora (punto medio entre comprador y vendedor) menos lo pagado"
                    >
                      {formatUsd(pnl, true)}
                    </p>
                  </div>
                  {airPocket ? (
                    <p
                      className="m-0 mt-1 text-xs text-muted dark:text-muted-inv"
                      title="Hay un hueco entre lo que ofrece el único comprador y lo que piden los vendedores. Vender ahora regalaría la apuesta; el bot no vende en un hueco así (el stop exige que también bajen los vendedores)."
                    >
                      Hueco de liquidez: comprador lejos ({bestBid == null ? "—" : `${Math.round(bestBid * 100)}¢`}),
                      vendedores firmes ({bestAsk == null ? "—" : `${Math.round(bestAsk * 100)}¢`}). Si vendieras ahora:{" "}
                      <span className="font-tape">{formatUsd(forcedPnl, true)}</span> — el bot aguanta.
                    </p>
                  ) : null}

                  {/* Second line: the two numbers that matter, plus how close
                      to cashing out — all inline, nothing stacked. */}
                  <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-muted dark:text-muted-inv">
                    <span>
                      Arriesgó{" "}
                      <strong className="font-tape text-ink dark:text-ink-inv">{formatUsd(paid)}</strong>
                    </span>
                    <span title="Rango entre vender al 0.99 antes de que resuelva y liquidar a $1.00">
                      Si acierta{" "}
                      <strong className="font-tape text-edge dark:text-edge-dark">
                        {formatUsd(profitTypical, true) === formatUsd(profitBest, true)
                          ? formatUsd(profitBest, true)
                          : `${formatUsd(profitTypical, true)} – ${formatUsd(profitBest)}`}
                      </strong>
                    </span>
                    <span className="ml-auto inline-flex shrink-0 items-center gap-1.5">
                      <span className="h-1.5 w-14 overflow-hidden rounded-full bg-ink/10 dark:bg-white/10">
                        {readyPct == null ? null : (
                          <span
                            className="block h-full rounded-full bg-edge motion-safe:animate-barup dark:bg-edge-dark"
                            style={{ width: `${readyPct}%` }}
                          />
                        )}
                      </span>
                      {readyPct == null ? "sin libro" : `${readyPct}% listo`}
                    </span>
                  </div>

                  {/* Question truncated to one line — full text on hover/expand.
                      Links to the Polymarket event page when we can resolve it. */}
                  {href ? (
                    <a
                      href={href}
                      target="_blank"
                      rel="noreferrer"
                      title={position.title}
                      className="m-0 mt-1 flex min-w-0 items-center gap-1 text-sm text-muted underline decoration-current/25 underline-offset-2 hover:decoration-current dark:text-muted-inv"
                    >
                      <span className="truncate">{position.title}</span>
                      <ExternalLink
                        size={11}
                        strokeWidth={2}
                        className="icon-muted shrink-0"
                        aria-hidden
                      />
                    </a>
                  ) : (
                    <p
                      className="m-0 mt-1 truncate text-sm text-muted dark:text-muted-inv"
                      title={position.title}
                    >
                      {position.title}
                    </p>
                  )}

                  <details className="mt-1.5 text-sm">
                    <summary className="label-mono m-0 inline min-h-9 cursor-pointer select-none py-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark [&::-webkit-details-marker]:hidden">
                      Detalles técnicos
                    </summary>
                    <div className="mt-2 grid grid-cols-1 gap-x-3 gap-y-1 border-t border-ink/8 pt-2 tabular-nums text-muted min-[420px]:grid-cols-2 dark:border-white/8 dark:text-muted-inv">
                      <span>Estado {exitStatusLabel(position.exit_status)}</span>
                      <span>Abierta hace {formatDuration(position.opened_at)}</span>
                      <span title="Extremo del día que usa la fuente contractual de resolución">
                        Temp. estación {reading ?? "—"}
                        {station ? ` · ${station}` : ""}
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
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </section>
  );
}
