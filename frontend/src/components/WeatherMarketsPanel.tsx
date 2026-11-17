import { useMemo, useState, type CSSProperties } from "react";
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

const CHIP_BY_TONE: Record<Verdict["tone"], string> = {
  edge: "k-irr",
  cold: "k-obs",
  muted: "k-sin",
};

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

const PAGE_SIZE = 20;
/** The ceiling the panel has always had; "Mostrar 20 más" walks up to it. */
const MAX_VISIBLE = 80;

interface VerdictGroup {
  label: string;
  tone: Verdict["tone"];
  total: number;
  markets: DiscoveredMarket[];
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
  const [limit, setLimit] = useState(PAGE_SIZE);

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

  const shown = Math.min(limit, MAX_VISIBLE);
  const visible = useMemo(() => ordered.slice(0, shown), [ordered, shown]);

  // The sort already keeps each verdict together, so a group is a run of rows
  // sharing a label. The count in its heading is the whole filtered set, not
  // just the rows loaded so far.
  const totals = useMemo(() => {
    const out = new Map<string, number>();
    for (const market of ordered) {
      const label = verdictOf(signalForMarket(signals, market.market_id)).label;
      out.set(label, (out.get(label) ?? 0) + 1);
    }
    return out;
  }, [ordered, signals]);

  const groups = useMemo(() => {
    const out: VerdictGroup[] = [];
    for (const market of visible) {
      const verdict = verdictOf(signalForMarket(signals, market.market_id));
      const last = out[out.length - 1];
      if (last && last.label === verdict.label) {
        last.markets.push(market);
      } else {
        out.push({
          label: verdict.label,
          tone: verdict.tone,
          total: totals.get(verdict.label) ?? 0,
          markets: [market],
        });
      }
    }
    return out;
  }, [totals, visible, signals]);

  // Cap Gamma art fetches — the rest still get a Polymarket link from the
  // discovery slug, just without the market thumbnail.
  const metaByMarket = useGammaMarketMeta(visible.slice(0, 36).map((m) => m.market_id));

  const laneIndex = LANES.findIndex((item) => item.id === lane);
  let rowIndex = 0;

  return (
    <section
      id="section-markets"
      className="boleto-panel boleto-markets boleto-anchor"
      aria-labelledby="watched-bets-title"
    >
      <div className="boleto-panel-heading mk-heading">
        <div className="min-w-0">
          <h2 id="watched-bets-title" className="section-title">Mercados de hoy</h2>
          <p className="meta m-0 mt-1">
            Estaciones en observación
            <span className="mx-1.5" aria-hidden>·</span>
            {formatTargetDate(targetDate)}
          </p>
        </div>
        <p className="meta m-0 mk-tally">
          <b>{markets.length.toLocaleString("es-MX")}</b> vigilados
          <span className="mx-1.5" aria-hidden>·</span>
          <b>{evaluatedCount.toLocaleString("es-MX")}</b> evaluados
        </p>
      </div>
      <div className="filters">
        <div
          className="seg"
          role="group"
          aria-label="Filtrar por tipo de contrato"
          style={{ "--seg-i": laneIndex } as CSSProperties}
        >
          <span className="seg-thumb" aria-hidden />
          {LANES.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() => {
                setLane(item.id);
                setLimit(PAGE_SIZE);
              }}
              aria-pressed={lane === item.id}
              className="market-filter"
            >
              {item.label}
            </button>
          ))}
        </div>
        <label className="search">
          <Search size={15} className="icon-muted shrink-0" aria-hidden />
          <span className="sr-only">Buscar mercado</span>
          <input
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setLimit(PAGE_SIZE);
            }}
            placeholder="Ciudad, estación o pregunta"
            className="min-w-0 flex-1 border-0 bg-transparent text-sm outline-none placeholder:text-muted"
          />
        </label>
      </div>

      <div className="mk-b">
      {visible.length === 0 ? (
        <p className="plain m-0 px-5 py-12 text-center">
          {markets.length === 0
            ? `No hay mercados de temperatura para ${targetDate}.`
            : "Ningún mercado coincide con ese filtro."}
        </p>
      ) : (
        <div
          className="mk-scroll"
          tabIndex={0}
          role="region"
          aria-label="Lista de mercados de hoy"
        >
        <div className="mk-board">
          <div className="mk-head" aria-hidden>
            <span className="mk-h-who">Estación</span>
            <span className="mk-h-con">Contrato</span>
            <span className="mk-h-rd">Lectura</span>
            <span className="mk-h-vd">Veredicto</span>
            <span className="mk-h-px">Compra</span>
          </div>
          {groups.map((group) => (
            <section
              key={group.label}
              aria-label={`${group.label}: ${group.total.toLocaleString("es-MX")} mercados`}
            >
              <h3 className="mk-band m-0">
                <span className={`market-chip ${CHIP_BY_TONE[group.tone]}`}>{group.label}</span>
                <span className="mk-band-n">{group.total.toLocaleString("es-MX")}</span>
              </h3>
              <ul className="mk m-0 list-none p-0">
                {group.markets.map((market) => {
                  const spec = market.resolution_spec;
                  const signal = signalForMarket(signals, market.market_id);
                  const verdict = verdictOf(signal);
                  const kind = laneOf(market.question) === "min" ? "Mínima" : "Máxima";
                  const city = spec?.city || "Ciudad desconocida";
                  const meta = metaByMarket[market.market_id];
                  const href = polymarketMarketHref(
                    market.event_slug || meta?.eventSlug,
                    market.slug || meta?.slug,
                  );
                  const marketImage = meta?.image ?? null;
                  const edgeLabel = formatEdge(signal?.net_edge);
                  const reading = signal
                    ? `${Math.round(Number(signal.observed_extreme))}°${signal.observed_unit}`
                    : "—";
                  const readingLabel = signal
                    ? `Lectura observada ${reading} en ${signal.station_id}`
                    : "Aún sin lectura evaluada";
                  const where = [spec?.station_id, sourceHost(spec?.resolution_source)]
                    .filter(Boolean)
                    .join(" · ");
                  const delay = `${Math.min(rowIndex++, 6) * 100}ms`;

                  return (
                    <li
                      key={market.market_id}
                      className="mk-row boleto-row animate-enter"
                      style={{ animationDelay: delay }}
                    >
                      {marketImage ? (
                        <img
                          src={marketImage}
                          alt=""
                          width={32}
                          height={32}
                          loading="lazy"
                          decoding="async"
                          className="mk-thumb"
                        />
                      ) : (
                        <span className="mk-thumb mk-thumb-empty" aria-hidden />
                      )}
                      <div className="mk-who">
                        <p className="mk-city m-0">{city}</p>
                        <p className="meta m-0 truncate">{where}</p>
                      </div>
                      <p className="mk-con m-0">
                        <b>{contractDegree(market.question)}</b>
                        <span>{kind}</span>
                      </p>
                      <p
                        className={`mk-rd m-0 ${signal ? "text-t6" : "text-muted"}`}
                        title={readingLabel}
                        aria-label={readingLabel}
                      >
                        {reading}
                      </p>
                      <p className="mk-vd m-0">
                        <span className={`market-chip ${CHIP_BY_TONE[verdict.tone]}`}>
                          {verdict.label}
                        </span>
                      </p>
                      <p className="mk-px m-0">
                        <b>{formatCents(signal?.ask_price)}</b>
                        <span>
                          {signal?.outcome ?? "—"}
                          {edgeLabel ? <span className="text-t6"> {edgeLabel}</span> : null}
                        </span>
                      </p>
                      {href ? (
                        <a
                          href={href}
                          target="_blank"
                          rel="noopener noreferrer"
                          aria-label={`Abrir mercado de Polymarket: ${market.question} (nueva pestaña)`}
                          className="mk-q"
                        >
                          <span>{market.question}</span>
                          <ExternalLink size={12} strokeWidth={2} className="icon-muted shrink-0" aria-hidden />
                        </a>
                      ) : (
                        <p className="mk-q m-0">
                          <span>{market.question}</span>
                        </p>
                      )}
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </div>
        </div>
      )}
      </div>

      <footer className="mk-more">
          <div className="mk-foot-legend">
            {Array.from(totals.entries()).map(([label, count]) => (
              <span key={label}>
                <b>{count.toLocaleString("es-MX")}</b> {label}
              </span>
            ))}
            <span className="mk-foot-note">
              Mostrando {visible.length.toLocaleString("es-MX")} de{" "}
              {filtered.length.toLocaleString("es-MX")} mercados
            </span>
          </div>
          {shown < Math.min(filtered.length, MAX_VISIBLE) ? (
            <button
              type="button"
              className="mk-more-btn"
              onClick={() => setLimit((n) => n + PAGE_SIZE)}
            >
              Mostrar {PAGE_SIZE} más
            </button>
          ) : null}
      </footer>
    </section>
  );
}
