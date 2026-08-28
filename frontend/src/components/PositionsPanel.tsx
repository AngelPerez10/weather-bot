import { useMemo } from "react";
import { BriefcaseBusiness } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import type { PaperAccount, PaperPosition } from "@/lib/types";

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

function exitStatusLabel(status?: string): string {
  switch (status) {
    case "confirming_entry":
      return "Confirmando la entrada";
    case "waiting_fresh_book":
      return "Esperando un libro fresco";
    case "waiting_full_depth_0.99":
      return "Falta profundidad compradora a 99¢";
    case "executable_0.99":
      return "Venta ejecutable a 99¢";
    case "waiting_buyer_0.99":
      return "Esperando comprador real a 99¢";
    default:
      return "Salida publicada a 99¢";
  }
}

/**
 * Open paper bets — classic station tickets with Pagaste / Si aciertas.
 * Sorted by soonest market day.
 */
export function PositionsPanel({
  positions,
  account,
}: {
  positions: PaperPosition[];
  account: PaperAccount | null;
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

  const deployed = Number(account?.deployed ?? 0);

  return (
    <section
      className="station-panel flex max-h-[min(32rem,70dvh)] min-h-[14rem] w-full min-w-0 flex-col overflow-hidden motion-safe:animate-rise sm:max-h-[min(40rem,70vh)] sm:min-h-[18rem]"
      style={{ animationDelay: "240ms" }}
      aria-label="Posiciones abiertas"
    >
      <div className="shrink-0 border-b border-ink/8 px-4 py-3 sm:px-5 dark:border-white/8">
        <div className="flex items-start gap-3">
          <IconBadge icon={BriefcaseBusiness} className="mt-0.5" />
          <div>
            <p className="label-mono m-0 mb-1">Posiciones paper</p>
            <h2 className="section-title">Todas las apuestas abiertas</h2>
            <p className="plain mt-2 m-0">
              Cada posición de temperatura aparece aquí con outcome, entrada, acciones y pago
              posible.
            </p>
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
          <ul className="m-0 grid list-none grid-cols-1 gap-px bg-ink/8 p-0 md:grid-cols-2 dark:bg-white/8">
            {ordered.map((position, i) => {
              const paid = Number(position.cost_basis);
              const shares = Number(position.shares);
              const entry = Number(position.average_entry);
              const payout = shares;
              const profit = Math.max(0, payout - paid);
              const cents = Math.round(entry * 100);
              const yes = position.outcome === "Yes";
              const bestBid = position.best_bid == null ? null : Number(position.best_bid);
              const bestAsk = position.best_ask == null ? null : Number(position.best_ask);
              const exitPrice = Number(position.exit_order_price ?? 0.99);
              const exitDepth = Number(position.exit_bid_depth ?? 0);
              const queueAhead = Number(position.exit_queue_ahead_shares ?? 0);

              return (
                <li
                  key={position.position_id}
                  className="station-row bg-frost/80 px-4 py-3.5 motion-safe:animate-rise sm:px-5 dark:bg-frost-dark/80"
                  style={{ animationDelay: `${200 + i * 35}ms` }}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`inline-flex items-center rounded px-1.5 py-0.5 text-sm font-semibold tracking-wide ${
                            yes
                              ? "bg-edge/15 text-edge dark:bg-edge-dark/20 dark:text-edge-dark"
                              : "bg-warm/15 text-warm dark:bg-warm-dark/20 dark:text-warm-dark"
                          }`}
                        >
                          {yes ? "Sí" : "No"}
                        </span>
                        <span className="break-words font-tape text-xl leading-tight">
                          {position.city || "Ciudad"}
                        </span>
                        {position.target_date ? (
                          <span className="text-sm tabular-nums text-muted dark:text-muted-inv">
                            {formatDay(position.target_date)}
                          </span>
                        ) : null}
                      </div>
                      <p className="m-0 mt-1.5 break-words text-sm leading-snug text-muted dark:text-muted-inv">
                        {position.title}
                      </p>
                    </div>
                    <p
                      className={`m-0 shrink-0 font-tape text-xl tabular-nums ${
                        Number(position.unrealized_pnl) > 0
                          ? "text-edge dark:text-edge-dark"
                          : Number(position.unrealized_pnl) < 0
                            ? "text-warm dark:text-warm-dark"
                            : "text-muted dark:text-muted-inv"
                      }`}
                      title="PnL no realizado"
                    >
                      {formatUsd(Number(position.unrealized_pnl), true)}
                    </p>
                  </div>

                  <div className="mt-3 grid grid-cols-1 gap-3 min-[340px]:grid-cols-2">
                    <div>
                      <p className="label-mono m-0">Pagaste</p>
                      <p className="m-0 mt-1 font-tape text-2xl tabular-nums">
                        {formatUsd(paid)}
                      </p>
                      <p className="m-0 mt-1 text-sm text-muted dark:text-muted-inv">
                        a {cents}¢ · {shares.toFixed(2)} acciones · compra {entry.toFixed(3)}
                      </p>
                    </div>
                    <div>
                      <p className="label-mono m-0">Si aciertas</p>
                      <p className="m-0 mt-1 font-tape text-2xl tabular-nums text-edge dark:text-edge-dark">
                        {formatUsd(profit, true)}
                      </p>
                      <p className="m-0 mt-1 text-sm text-muted dark:text-muted-inv">
                        cobras {formatUsd(payout)} · marca {Number(position.mark_price).toFixed(3)}
                      </p>
                    </div>
                  </div>

                  {/* Distance from the live bid to the 0.99 exit, as a bar.
                      Empty when there is no book yet — never a guessed width. */}
                  <div className="mt-3 flex items-center gap-3">
                    <div className="h-2.5 min-w-0 flex-1 border border-ink/15 dark:border-white/15">
                      {bestBid == null ? null : (
                        <div
                          className="h-full origin-left bg-edge motion-safe:animate-barup dark:bg-edge-dark"
                          style={{
                            width: `${Math.max(0, Math.min(100, (bestBid / exitPrice) * 100))}%`,
                          }}
                        />
                      )}
                    </div>
                    <span className="label-mono m-0 shrink-0">
                      {bestBid == null
                        ? "sin libro"
                        : `${Math.round(bestBid * 100)}¢ → ${Math.round(exitPrice * 100)}¢`}
                    </span>
                  </div>

                  <div className="mt-3 border-t border-ink/8 pt-3 text-sm dark:border-white/8">
                    <div className="grid grid-cols-2 gap-x-3 gap-y-1 tabular-nums text-muted dark:text-muted-inv">
                      <span>Comprador {bestBid == null ? "—" : `${Math.round(bestBid * 100)}¢`}</span>
                      <span>Vendedor {bestAsk == null ? "—" : `${Math.round(bestAsk * 100)}¢`}</span>
                      <span>Salida {Math.round(exitPrice * 100)}¢</span>
                      <span>Profundidad {exitDepth.toFixed(2)}</span>
                      <span>Cola delante {queueAhead.toFixed(2)}</span>
                      <span>Abierta {formatDuration(position.opened_at)}</span>
                    </div>
                    <p className="m-0 mt-2 font-medium text-ink dark:text-ink-inv">
                      {exitStatusLabel(position.exit_status)}
                    </p>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </section>
  );
}
