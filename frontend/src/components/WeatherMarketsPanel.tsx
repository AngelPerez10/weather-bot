import { useMemo, useState } from "react";
import type { DiscoveredMarket, PaperSignal } from "@/lib/types";
import { Search, ThermometerSun } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";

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
function contractDegree(question: string): string {
  const match = question.match(/(-?\d+)\s*°\s*([CF])/i);
  if (!match) return "—";
  return `${match[1]}°`;
}

/** Whether the contract is about the daily high or the daily low. */
function laneOf(question: string): Lane {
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

  return (
    <section
      className="station-panel flex h-[min(34rem,70dvh)] min-w-0 flex-col overflow-hidden motion-safe:animate-rise sm:h-[min(40rem,70vh)]"
      style={{ animationDelay: "160ms" }}
      aria-labelledby="watched-bets-title"
    >
      <div className="shrink-0 border-b border-ink/8 px-4 py-4 sm:px-5 dark:border-white/8">
        <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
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
            className="flex shrink-0 rounded-md border border-ink/12 p-0.5 dark:border-white/12"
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
                  className={`chip cursor-pointer border-0 px-3 py-1.5 transition-all duration-200 active:scale-95 ${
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

        <label className="mt-3 flex min-w-0 items-center gap-2 rounded-md border border-ink/10 bg-white/50 px-3 py-2.5 transition-all duration-200 focus-within:border-cold/40 focus-within:shadow-[0_0_0_3px_rgba(47,111,159,0.12)] dark:border-white/10 dark:bg-white/[0.04] dark:focus-within:border-cold-dark/40 dark:focus-within:shadow-[0_0_0_3px_rgba(109,179,232,0.14)]">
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
            {visible.map((market) => {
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
              cold: "border-cold/45 text-cold dark:border-cold-dark/50 dark:text-cold-dark",
              muted: "border-ink/20 text-muted dark:border-white/15 dark:text-muted-inv",
            }[verdict.tone];
            const kind = laneOf(market.question) === "min" ? "Mínima" : "Máxima";

            return (
              <li
                key={market.market_id}
                className="station-row grid grid-cols-[3.5rem_minmax(0,1fr)_auto] items-center gap-3 border-b border-ink/8 px-4 py-3 sm:grid-cols-[4rem_minmax(0,1fr)_5.5rem_7rem] sm:gap-4 sm:px-5 dark:border-white/8"
              >
                {/* Observed reading — the station's own number, not the contract's. */}
                <span
                  className={`font-tape text-right text-base leading-none tabular-nums sm:text-lg ${toneClass}`}
                  title={
                    signal
                      ? `Lectura observada en ${signal.station_id}`
                      : "Aún sin lectura evaluada"
                  }
                >
                  {signal ? `${Math.round(Number(signal.observed_extreme))}°` : "—"}
                </span>

                <div className="min-w-0">
                  <p className="m-0 truncate text-sm font-semibold leading-tight">
                    {spec?.city || "Ciudad desconocida"}
                  </p>
                  <p className="meta m-0 truncate" title={market.question}>
                    {kind} {contractDegree(market.question)}
                    {spec?.station_id ? ` · ${spec.station_id}` : ""}
                    <span className="hidden sm:inline">
                      {" · "}
                      {sourceHost(spec?.resolution_source)}
                    </span>
                  </p>
                </div>

                <div className="hidden text-right sm:block">
                  <p className="m-0 font-tape text-sm leading-none tabular-nums">
                    {formatCents(signal?.ask_price)}
                  </p>
                  <p className="label-mono m-0 mt-1">{signal?.outcome ?? "—"}</p>
                </div>

                <span
                  className={`chip inline-flex items-center justify-center border px-2.5 py-1 text-center ${chipClass}`}
                >
                  {verdict.label}
                </span>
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
