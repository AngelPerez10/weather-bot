import { useMemo, useState } from "react";
import type { DiscoveredMarket, PaperSignal } from "@/lib/types";
import { ExternalLink, Search, ThermometerSun } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import { useGammaMarketMeta } from "@/hooks/useGammaMarketMeta";
import { polymarketEventHref } from "@/lib/polymarketLinks";

type Lane = "all" | "max" | "min";

const LANES: { id: Lane; label: string }[] = [
  { id: "all", label: "Todos" },
  { id: "max", label: "Máxima" },
  { id: "min", label: "Mínima" },
];

function formatTargetDate(value: string) {
  const parsed = new Date(`${value}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return value;
  return new Intl.DateTimeFormat("es-MX", {
    weekday: "long",
    day: "numeric",
    month: "long",
  }).format(parsed);
}

function sourceHost(url: string | null | undefined): string {
  if (!url) return "sin confirmar";
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

/**
 * The contract's own degree, read off the question text.
 * Range markets ("between 90-91") keep the lower bound as the anchor.
 */
export function contractDegree(question: string): string {
  const match = question.match(/(-?\d+)\s*°\s*([CF])/i);
  if (!match) return "—";
  return `${match[1]}°`;
}

/** Whether the contract is about the daily high or the daily low. */
export function laneOf(question: string): Lane {
  const lower = question.toLowerCase();
  if (lower.includes("lowest") || lower.includes("minimum")) return "min";
  if (lower.includes("highest") || lower.includes("maximum")) return "max";
  return "all";
}

type Verdict = { label: string; tone: "edge" | "cold" | "muted" };

/**
 * The desk's own read on a candidate, not a re-derivation of it.
 * `first_mover_observation` means the station already crossed the contract
 * irreversibly; a non-positive net edge means the quote leaves nothing after
 * fees, however good the weather is.
 */
function verdictOf(signal: PaperSignal | undefined): Verdict {
  if (!signal) return { label: "Sin señal", tone: "muted" };
  if (signal.first_mover_observation) return { label: "Irreversible", tone: "edge" };
  if (Number(signal.net_edge) <= 0) return { label: "Sin margen", tone: "muted" };
  return { label: "Observando", tone: "cold" };
}

function formatCents(value: string | number | undefined): string {
  const n = Number(value ?? NaN);
  if (!Number.isFinite(n)) return "—";
  return `${(n * 100).toFixed(1)}¢`;
}

function formatEdge(value: string | number | undefined): string | null {
  const n = Number(value ?? NaN);
  if (!Number.isFinite(n) || n <= 0) return null;
  return `+${(n * 100).toFixed(1)}¢`;
}

export function WeatherMarketsPanel({
  markets,
  signals,
  targetDate,
}: {
  markets: DiscoveredMarket[];
  signals: PaperSignal[];
  targetDate: string;
}) {
  // One signal per market: the "No" leg is the side this desk actually buys.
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

  const [query, setQuery] = useState("");
  const [lane, setLane] = useState<Lane>("all");

  const filtered = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase("es");
    return markets.filter((market) => {
      if (lane !== "all" && laneOf(market.question) !== lane) return false;
      if (!needle) return true;
      const spec = market.resolution_spec;
      return [
        market.question,
        spec?.city,
        spec?.station_id,
        spec?.station_name,
        spec?.resolution_source,
      ]
        .filter(Boolean)
        .join(" ")
        .toLocaleLowerCase("es")
        .includes(needle);
    });
  }, [markets, query, lane]);

  // Most discovered contracts are never evaluated (no station, wrong local
  // date, rules unparsed). Lead with the ones the desk actually has a reading
  // for, strongest verdict first, so the panel opens on live work.
  const ordered = useMemo(() => {
    const rank = (market: DiscoveredMarket) => {
      const signal = signalByMarket.get(market.market_id);
      if (!signal) return 3;
      if (signal.first_mover_observation) return 0;
      return Number(signal.net_edge) > 0 ? 1 : 2;
    };
    return [...filtered].sort((a, b) => rank(a) - rank(b));
  }, [filtered, signalByMarket]);

  const visible = ordered.slice(0, 80);
  // Cap Gamma art fetches — the rest still get a Polymarket link from the
  // discovery slug, just without the market thumbnail.
  const metaByMarket = useGammaMarketMeta(visible.slice(0, 36).map((m) => m.market_id));

  return (
    <section
      className="station-panel desk-panel-h flex min-w-0 flex-col overflow-hidden motion-safe:animate-rise"
      style={{ animationDelay: "160ms" }}
      aria-labelledby="watched-bets-title"
    >
      <div className="shrink-0 border-b border-ink/8 px-3 py-3 sm:px-5 sm:py-4 dark:border-white/8">
        <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between sm:gap-x-4">
          <div className="flex min-w-0 items-start gap-3">
            <IconBadge icon={ThermometerSun} className="mt-0.5" />
            <div className="min-w-0">
              <p className="label-mono m-0">Mercados de hoy</p>
              <h2 id="watched-bets-title" className="section-title mt-1">
                Estaciones en observación
              </h2>
              <p className="meta m-0 mt-1 capitalize">
                {formatTargetDate(targetDate)}
                <span className="mx-1.5" aria-hidden>
                  ·
                </span>
                <span className="normal-case">
                  {markets.length.toLocaleString("es-MX")} vigilados ·{" "}
                  {signalByMarket.size.toLocaleString("es-MX")} evaluados
                </span>
              </p>
            </div>
          </div>

          <div
            className="flex w-full shrink-0 rounded-md border border-ink/12 p-0.5 sm:w-auto dark:border-white/12"
            role="group"
            aria-label="Filtrar por tipo de contrato"
          >
            {LANES.map((item) => {
              const on = lane === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setLane(item.id)}
                  aria-pressed={on}
                  className={`chip min-h-10 flex-1 cursor-pointer border-0 px-3 py-1.5 transition-all duration-200 active:scale-95 sm:min-h-9 sm:flex-none ${
                    on
                      ? "bg-edge text-frost shadow-[0_2px_10px_-2px_rgba(31,138,90,0.5)] dark:bg-edge-dark dark:text-frost-dark dark:shadow-[0_2px_10px_-2px_rgba(74,214,154,0.4)]"
                      : "bg-transparent text-muted hover:bg-cold/12 dark:text-muted-inv dark:hover:bg-cold-dark/12"
                  }`}
                >
                  {item.label}
                </button>
              );
            })}
          </div>
        </div>

        <label className="mt-3 flex min-h-11 min-w-0 items-center gap-2 rounded-md border border-ink/10 bg-white/50 px-3 py-2.5 transition-all duration-200 focus-within:border-cold/40 focus-within:shadow-[0_0_0_3px_rgba(47,111,159,0.12)] dark:border-white/10 dark:bg-white/[0.04] dark:focus-within:border-cold-dark/40 dark:focus-within:shadow-[0_0_0_3px_rgba(109,179,232,0.14)]">
          <Search size={15} className="icon-muted shrink-0" aria-hidden />
          <span className="sr-only">Buscar mercado</span>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Ciudad, estación o pregunta"
            className="min-w-0 flex-1 border-0 bg-transparent text-sm outline-none placeholder:text-muted/70 dark:placeholder:text-muted-inv/70"
          />
        </label>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        {visible.length === 0 ? (
          <p className="plain m-0 px-5 py-12 text-center">
            {markets.length === 0
              ? `No hay mercados de temperatura para ${targetDate}.`
              : "Ningún mercado coincide con ese filtro."}
          </p>
        ) : (
          <ul className="m-0 list-none p-0">
            {visible.map((market, index) => {
              const spec = market.resolution_spec;
              const signal = signalByMarket.get(market.market_id);
              const verdict = verdictOf(signal);
              const toneClass = {
                edge: "text-edge dark:text-edge-dark",
                cold: "text-cold dark:text-cold-dark",
                muted: "text-muted dark:text-muted-inv",
              }[verdict.tone];
              const chipClass = {
                edge: "border-edge/45 bg-edge/10 text-edge dark:border-edge-dark/50 dark:bg-edge-dark/12 dark:text-edge-dark",
                cold: "border-cold/45 bg-cold/8 text-cold dark:border-cold-dark/50 dark:bg-cold-dark/10 dark:text-cold-dark",
                muted: "border-ink/20 bg-ink/[0.03] text-muted dark:border-white/15 dark:bg-white/[0.04] dark:text-muted-inv",
              }[verdict.tone];
              const railClass = {
                edge: "bg-edge dark:bg-edge-dark",
                cold: "bg-cold dark:bg-cold-dark",
                muted: "bg-ink/20 dark:bg-white/20",
              }[verdict.tone];
              const kind = laneOf(market.question) === "min" ? "Mínima" : "Máxima";
              const city = spec?.city || "Ciudad desconocida";
              const meta = metaByMarket[market.market_id];
              const href = polymarketEventHref(
                market.event_slug || meta?.eventSlug,
                market.slug || meta?.slug,
              );
              const marketImage = meta?.image ?? null;
              const edgeLabel = formatEdge(signal?.net_edge);
              const readingLabel = signal
                ? `Lectura observada ${Math.round(Number(signal.observed_extreme))}° en ${signal.station_id}`
                : "Aún sin lectura evaluada";

              return (
                <li
                  key={market.market_id}
                  className="station-row border-b border-ink/8 px-3 py-3 motion-safe:animate-rise sm:px-5 dark:border-white/8"
                  style={{ animationDelay: `${Math.min(index, 12) * 28}ms` }}
                >
                  <div className="flex gap-2.5 sm:gap-4">
                    <span
                      className={`mt-1 w-0.5 shrink-0 self-stretch rounded-full ${railClass}`}
                      aria-hidden
                    />

                    <div className="min-w-0 flex-1">
                      <div className="grid grid-cols-[2.75rem_minmax(0,1fr)_auto] items-start gap-2 sm:grid-cols-[3.75rem_minmax(0,1fr)_auto_auto] sm:gap-4">
                        <span
                          className={`pt-0.5 text-right font-tape text-lg leading-none tabular-nums sm:text-2xl ${toneClass}`}
                          title={readingLabel}
                          aria-label={readingLabel}
                        >
                          {signal ? `${Math.round(Number(signal.observed_extreme))}°` : "—"}
                        </span>

                        <div className="min-w-0">
                          <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                            {href ? (
                              <a
                                href={href}
                                target="_blank"
                                rel="noopener noreferrer"
                                aria-label={`Abrir mercado de Polymarket: ${city} (nueva pestaña)`}
                                title={market.question}
                                className="group inline-flex min-h-7 max-w-full cursor-pointer items-center gap-1 truncate text-sm font-semibold leading-tight text-ink underline decoration-current/25 underline-offset-2 transition-colors duration-150 hover:decoration-current focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost sm:text-[0.95rem] dark:text-ink-inv dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark"
                              >
                                <span className="truncate">{city}</span>
                                <ExternalLink
                                  size={11}
                                  strokeWidth={2}
                                  className="icon-muted shrink-0 opacity-70 transition-transform duration-150 group-hover:translate-x-0.5 group-hover:-translate-y-0.5"
                                  aria-hidden
                                />
                              </a>
                            ) : (
                              <p className="m-0 truncate text-sm font-semibold leading-tight sm:text-[0.95rem]">
                                {city}
                              </p>
                            )}
                            <span
                              className={`chip inline-flex min-h-7 items-center justify-center border px-2 py-0.5 text-center ${chipClass}`}
                            >
                              {verdict.label}
                            </span>
                          </div>
                          <p className="meta m-0 mt-1 truncate" title={market.question}>
                            {kind} {contractDegree(market.question)}
                            {spec?.station_id ? ` · ${spec.station_id}` : ""}
                            <span className="hidden sm:inline">
                              {" · "}
                              {sourceHost(spec?.resolution_source)}
                            </span>
                          </p>

                          {/* Compact Polymarket cue under the station line. */}
                          <div className="mt-1.5 flex min-w-0 items-center gap-1.5">
                            {marketImage ? (
                              <img
                                src={marketImage}
                                alt=""
                                width={16}
                                height={16}
                                loading="lazy"
                                decoding="async"
                                className="h-4 w-4 shrink-0 border border-ink/10 object-cover dark:border-white/10"
                              />
                            ) : null}
                            {href ? (
                              <a
                                href={href}
                                target="_blank"
                                rel="noopener noreferrer"
                                aria-label={`Abrir en Polymarket: ${market.question} (nueva pestaña)`}
                                className="meta m-0 min-w-0 truncate cursor-pointer underline decoration-current/20 underline-offset-2 transition-colors duration-150 hover:decoration-current focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-1 focus-visible:ring-offset-frost dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark"
                                title={market.question}
                              >
                                {market.question}
                              </a>
                            ) : (
                              <p className="meta m-0 truncate" title={market.question}>
                                {market.question}
                              </p>
                            )}
                          </div>
                        </div>

                        <div className="hidden min-w-[4.5rem] text-right sm:block">
                          <p className="m-0 font-tape text-sm leading-none tabular-nums">
                            {formatCents(signal?.ask_price)}
                          </p>
                          <p className="label-mono m-0 mt-1.5">
                            {signal?.outcome ?? "—"}
                            {edgeLabel ? (
                              <span className="ml-1.5 normal-case tracking-normal text-edge dark:text-edge-dark">
                                {edgeLabel}
                              </span>
                            ) : null}
                          </p>
                        </div>

                        <div className="text-right sm:hidden">
                          <p className="m-0 font-tape text-sm tabular-nums">
                            {formatCents(signal?.ask_price)}
                          </p>
                          <p className="label-mono m-0 mt-1">{signal?.outcome ?? "—"}</p>
                        </div>
                      </div>
                    </div>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {filtered.length > visible.length ? (
        <p className="meta m-0 shrink-0 border-t border-ink/8 px-5 py-3 text-center dark:border-white/8">
          Mostrando 80 de {filtered.length.toLocaleString("es-MX")} mercados.
        </p>
      ) : null}
    </section>
  );
}
