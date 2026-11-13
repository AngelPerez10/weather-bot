import { useMemo, useState } from "react";
import type { DiscoveredMarket, PaperSignal } from "@/lib/types";
import { ExternalLink, Search } from "lucide-react";
import { signalForMarket } from "@/lib/reasons";
import { useGammaMarketMeta } from "@/hooks/useGammaMarketMeta";
import { polymarketMarketHref } from "@/lib/polymarketLinks";

type Lane = "all" |"max" |"min";

const LANES: { id: Lane; label: string }[] = [
  { id: "all", label: "Todos" },
  { id: "max", label: "Máxima" },
  { id: "min", label: "Mínima" },
];

function formatTargetDate(value: string) {
  const parsed = new Date(`${value}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return value;
  const formatted = new Intl.DateTimeFormat("es-MX", {
    weekday: "long",
    day: "numeric",
    month: "long",
  }).format(parsed);
  return formatted.charAt(0).toLocaleUpperCase("es-MX") + formatted.slice(1);
}

function sourceHost(url: string | null | undefined): string {
  if (!url) return"sin confirmar";
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

/**
 * The contract's own degree, read off the question text.
 * Range markets ("between 90-91") keep both bounds and their unit.
 */
export function contractDegree(question: string): string {
  // A hyphen is a minus sign only when no digit precedes it: in "68-69°F" it
  // joins a band, and reading it as "-69" showed impossible negative degrees.
  const match = question.match(/(?<!\d)(-?\d+)\s*(?:[-–]\s*(-?\d+)\s*)?°\s*([CF])/i);
  if (!match) return "—";
  const unit = match[3].toUpperCase();
  return match[2] ? `${match[1]}–${match[2]}°${unit}` : `${match[1]}°${unit}`;
}

/** Whether the contract is about the daily high or the daily low. */
export function laneOf(question: string): Lane {
  const lower = question.toLowerCase();
  if (lower.includes("lowest") || lower.includes("minimum")) return"min";
  if (lower.includes("highest") || lower.includes("maximum")) return"max";
  return"all";
}

type Verdict = { label: string; tone: "edge" |"cold" |"muted" };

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
  if (!Number.isFinite(n)) return"—";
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
  const evaluatedCount = new Set(signals.map((signal) => signal.market_id)).size;

  const [query, setQuery] = useState("");
  const [lane, setLane] = useState<Lane>("all");

  const filtered = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase("es");
    return markets.filter((market) => {
      if (lane !=="all" && laneOf(market.question) !== lane) return false;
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
      const signal = signalForMarket(signals, market.market_id);
      if (!signal) return 3;
      if (signal.first_mover_observation) return 0;
      return Number(signal.net_edge) > 0 ? 1 : 2;
    };
    return [...filtered].sort((a, b) => rank(a) - rank(b));
  }, [filtered, signals]);

  const visible = ordered.slice(0, 80);
  // Cap Gamma art fetches — the rest still get a Polymarket link from the
  // discovery slug, just without the market thumbnail.
  const metaByMarket = useGammaMarketMeta(visible.slice(0, 36).map((m) => m.market_id));

  return (
    <section
      className="boleto-panel boleto-markets flex min-w-0 flex-col overflow-hidden"
      aria-labelledby="watched-bets-title"
    >
      <div className="boleto-panel-heading">
        <h2 id="watched-bets-title" className="section-title">Mercados de hoy</h2>
        <p className="meta m-0 mt-1">Estaciones en observación</p>
        <p className="meta m-0 mt-1">
          {formatTargetDate(targetDate)}
          <span className="mx-1.5" aria-hidden>·</span>
          <span className="normal-case">
            {markets.length.toLocaleString("es-MX")} vigilados ·{" "}
            {evaluatedCount.toLocaleString("es-MX")} evaluados
          </span>
        </p>
      </div>
      <div className="filters">
          <div
            className="seg"
            role="group"
            aria-label="Filtrar por tipo de contrato"
          >
            {LANES.map((item) => {
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setLane(item.id)}
                  aria-pressed={lane === item.id}
                  className="market-filter"
                >
                  {item.label}
                </button>
              );
            })}
          </div>
        <label className="search">
          <Search size={15} className="icon-muted shrink-0" aria-hidden />
          <span className="sr-only">Buscar mercado</span>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Ciudad, estación o pregunta"
            className="min-w-0 flex-1 border-0 bg-transparent text-sm outline-none placeholder:text-muted"
          />
        </label>
      </div>

      <div className="market-scroll">
        {visible.length === 0 ? (
          <p className="plain m-0 px-5 py-12 text-center">
            {markets.length === 0
              ? `No hay mercados de temperatura para ${targetDate}.`
              : "Ningún mercado coincide con ese filtro."}
          </p>
        ) : (
          <ul className="mk m-0 list-none p-0">
            {visible.map((market) => {
              const spec = market.resolution_spec;
              const signal = signalForMarket(signals, market.market_id);
              const verdict = verdictOf(signal);
              const toneClass = {
                edge: "text-t6",
                cold: "text-t6",
                muted: "text-muted",
              }[verdict.tone];
              const chipClass = { edge: "k-irr", cold: "k-obs", muted: "k-sin" }[verdict.tone];
              const kind = laneOf(market.question) === "min" ? "Mínima" : "Máxima";
              const city = spec?.city || "Ciudad desconocida";
              const meta = metaByMarket[market.market_id];
              const href = polymarketMarketHref(
                market.event_slug || meta?.eventSlug,
                market.slug || meta?.slug,
              );
              const marketImage = meta?.image ?? null;
              const edgeLabel = formatEdge(signal?.net_edge);
              const reading = signal ? `${Math.round(Number(signal.observed_extreme))}°${signal.observed_unit}` : "—";
              const readingLabel = signal
                ? `Lectura observada ${reading} en ${signal.station_id}`
                : "Aún sin lectura evaluada";

              return (
                <li
                  key={market.market_id}
                  className="boleto-row border-b border-t2 px-3 py-3 sm:px-5"
                >
                  <div className="flex gap-2.5 sm:gap-4">
                    <div className="min-w-0 flex-1">
                      <div className="market-grid">
                        <span
                          className={`pt-0.5 text-right font-mono text-lg leading-none tabular-nums sm:text-2xl ${toneClass}`}
                          title={readingLabel}
                          aria-label={readingLabel}
                        >
                          {reading}
                        </span>

                        <div className="min-w-0">
                          <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                            {href ? (
                              <a
                                href={href}
                                target="_blank"
                                rel="noopener noreferrer"
                                aria-label={`Abrir mercado de Polymarket: ${market.question} (nueva pestaña)`}
                                title={market.question}
                                className="group inline-flex min-h-7 max-w-full cursor-pointer items-center gap-1 truncate text-sm font-semibold leading-tight text-ink underline decoration-current/25 underline-offset-2 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-t6 focus-visible:ring-offset-2 focus-visible:ring-offset-t0 sm:text-[0.95rem]"
                              >
                                <span className="truncate">{city}</span>
                                <ExternalLink
                                  size={11}
                                  strokeWidth={2}
                                  className="icon-muted shrink-0 opacity-70 transition-transform duration-150"
                                  aria-hidden
                                />
                              </a>
                            ) : (
                              <p className="m-0 truncate text-sm font-semibold leading-tight sm:text-[0.95rem]">
                                {city}
                              </p>
                            )}
                            <span
                              className={`market-chip ${chipClass}`}
                            >
                              {verdict.label}
                            </span>
                          </div>
                          <p className="meta m-0 mt-1 truncate" title={market.question}>
                            {kind} {contractDegree(market.question)}
                            {spec?.station_id ? ` · ${spec.station_id}` : ""}
                            <span className="market-host">
                              {" ·"}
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
                                className="h-4 w-4 shrink-0 border border-t2 object-cover"
                              />
                            ) : null}
                            {href ? (
                              <a
                                href={href}
                                target="_blank"
                                rel="noopener noreferrer"
                                aria-label={`Abrir en Polymarket: ${market.question} (nueva pestaña)`}
                                className="meta m-0 min-w-0 truncate cursor-pointer underline decoration-current/20 underline-offset-2 transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-t6 focus-visible:ring-offset-1 focus-visible:ring-offset-t0"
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

                        <div className="market-price">
                          <p className="m-0 font-mono text-sm leading-none tabular-nums">
                            {formatCents(signal?.ask_price)}
                          </p>
                          <p className="label-mono m-0 mt-1.5">
                            {signal?.outcome ?? "—"}
                            {edgeLabel ? (
                              <span className="ml-1.5 normal-case tracking-normal text-t6">
                                {edgeLabel}
                              </span>
                            ) : null}
                          </p>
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
        <p className="meta m-0 shrink-0 border-t border-t2 px-5 py-3 text-center">
          Mostrando 80 de {filtered.length.toLocaleString("es-MX")} mercados.
        </p>
      ) : null}
    </section>
  );
}
