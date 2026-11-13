import { Ban, Check, CloudSun, ExternalLink, Eye } from "lucide-react";
import { useMemo, useState, type CSSProperties } from "react";
import type { DiscoveredMarket, PaperSignal } from "@/lib/types";
import { useGammaMarketMeta } from "@/hooks/useGammaMarketMeta";
import { polymarketMarketHref } from "@/lib/polymarketLinks";
import { botVerdict, reasonLabel, topReasons } from "@/lib/reasons";
import { contractDegree, laneOf } from "@/components/WeatherMarketsPanel";

const verdictLabels = {
  entra: "Entra",
  observa: "Observa",
  rechaza: "Rechaza",
};

const verdictClasses = {
  entra: "v-ok",
  observa: "v-obs",
  rechaza: "v-no",
};

const verdictIcons = { entra: Check, observa: Eye, rechaza: Ban };
const signalTime = new Intl.DateTimeFormat("es-MX", { hour: "2-digit", minute: "2-digit", second: "2-digit" });

function formatSignalTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Hora no disponible" : signalTime.format(date);
}

function percent(value: string | number): string {
  const number = Number(value);
  return Number.isFinite(number) ? (number * 100).toFixed(1) : "—";
}

/** A probability or price as a 0-1 fraction for the gauge; null when unusable. */
function unit(value: string | number): number | null {
  const number = Number(value);
  return Number.isFinite(number) ? Math.min(1, Math.max(0, number)) : null;
}

const marketDay = new Intl.DateTimeFormat("es-MX", { day: "numeric", month: "short" });

function formatMarketDay(value: string): string {
  const date = new Date(`${value}T12:00:00`);
  return Number.isNaN(date.getTime()) ? value : marketDay.format(date);
}

function DecisionImage({ src }: { src: string | null }) {
  const [failedSource, setFailedSource] = useState<string | null>(null);
  const [loadedSource, setLoadedSource] = useState<string | null>(null);
  return (
    <span className="dec-thumb" aria-hidden>
      <span className="dec-thumb-empty"><CloudSun size={18} strokeWidth={1.5} /></span>
      {src && src !== failedSource ? (
        <img
          src={src}
          alt=""
          width={36}
          height={36}
          loading="lazy"
          decoding="async"
          onLoad={() => setLoadedSource(src)}
          onError={() => setFailedSource(src)}
          data-loaded={loadedSource === src}
          className="dec-thumb-img"
        />
      ) : null}
    </span>
  );
}

/**
 * The model's probability against the price the market asks, on one 0-100¢
 * track. The part up to the lower of the two is the shared ground; the gap
 * between them is the edge (green when the model is above the price, red when
 * the market asks more than the model believes). Decorative: the three figures
 * beside it carry the same numbers.
 */
function EdgeGauge({ probability, price }: { probability: string | number; price: string | number }) {
  const p = unit(probability);
  const a = unit(price);
  if (p === null || a === null) return <span className="dec-gauge dec-gauge-empty" aria-hidden />;
  const low = Math.min(p, a);
  const high = Math.max(p, a);
  return (
    <span
      className="dec-gauge"
      aria-hidden
      title="Probabilidad del modelo frente al precio de compra"
      style={{ "--g-low": `${low * 100}%`, "--g-gap": `${(high - low) * 100}%` } as CSSProperties}
    >
      <i className="dec-gauge-base" />
      <i className={`dec-gauge-gap ${p >= a ? "dec-gauge-pos" : "dec-gauge-neg"}`} />
    </span>
  );
}

export function BotDecisions({
  signals,
  markets,
}: {
  signals: PaperSignal[];
  markets: DiscoveredMarket[];
}) {
  const recent = [...signals]
    .sort((a, b) => Date.parse(b.generated_at) - Date.parse(a.generated_at))
    .slice(0, 6);
  const reasons = topReasons(signals, 4);
  const marketById = useMemo(() => new Map(markets.map((market) => [market.market_id, market])), [markets]);
  const counts = { entra: 0, observa: 0, rechaza: 0 };
  for (const signal of recent) counts[botVerdict(signal)] += 1;
  // Even discovered markets need Gamma metadata for their thumbnail.
  const metaById = useGammaMarketMeta(recent.map((signal) => signal.market_id));

  return (
    <section className="boleto-decisions dec" aria-labelledby="bot-decisions-title">
      <div className="boleto-decisions-heading">
        <h2 id="bot-decisions-title">Lo que decide el bot</h2>
        <p className="boleto-heading-meta">{recent.length} de {signals.length} · cada 60 s</p>
      </div>
      {recent.length > 0 ? (
        <div className="dec-summary" aria-label="Veredictos en las seis señales más recientes">
          <div className="dec-bar" aria-hidden>
            {(["entra", "observa", "rechaza"] as const).map((verdict) => (
              <i key={verdict} className={verdictClasses[verdict]} style={{ flexGrow: counts[verdict] }} />
            ))}
          </div>
          <div className="dec-legend">
            {(["entra", "observa", "rechaza"] as const).map((verdict) => (
              <span key={verdict}>
                <i className={verdictClasses[verdict]} aria-hidden />
                <b>{counts[verdict]}</b> {verdictLabels[verdict]}
              </span>
            ))}
            <span className="dec-legend-note">En las últimas {recent.length} señales</span>
          </div>
        </div>
      ) : null}
      {recent.length === 0 ? (
        <p className="boleto-decisions-empty">Aún no hay señales evaluadas.</p>
      ) : (
        <div className="dec-feed">
          <div className="dec-head" aria-hidden>
            <span>Decisión</span>
            <span>Mercado y selección</span>
            <span>Probabilidad · precio · margen</span>
          </div>
          <ol className="dec-list">
            {recent.map((signal, index) => {
              const verdict = botVerdict(signal);
              const VerdictIcon = verdictIcons[verdict];
              const lane = laneOf(signal.title);
              const kind = lane === "max" ? "máxima" : lane === "min" ? "mínima" : "temperatura";
              const yes = signal.outcome === "Yes";
              const side = yes ? "SÍ" : "NO";
              const market = marketById.get(signal.market_id);
              const meta = metaById[signal.market_id];
              const marketImage = meta?.image ?? null;
              const question = market?.question || signal.title;
              const betLabel = `${question} · ${side}`;
              const href = polymarketMarketHref(
                market?.event_slug || meta?.eventSlug,
                market?.slug || meta?.slug,
              );
              const edge = Number(signal.net_edge);
              const reading = Number.isFinite(Number(signal.observed_extreme))
                ? `${Number(signal.observed_extreme).toFixed(1)}°${signal.observed_unit}`
                : "—";
              const shownReasons = signal.reasons.slice(0, 2);
              const delay = `${Math.min(index, 6) * 100}ms`;

              return (
                <li
                  key={signal.signal_id}
                  className="dec-row animate-enter"
                  style={{ animationDelay: delay, "--d": delay } as CSSProperties}
                >
                  <div className="dec-verdict">
                    <span className={`verdict ${verdictClasses[verdict]}`}>
                      <VerdictIcon size={13} strokeWidth={2} aria-hidden />
                      {verdictLabels[verdict]}
                    </span>
                    <time dateTime={signal.generated_at} title={signal.generated_at}>
                      {formatSignalTime(signal.generated_at)}
                    </time>
                  </div>

                  <div className="dec-market">
                    <DecisionImage src={marketImage} />
                    <div className="dec-market-copy">
                      <h3>
                        {signal.city} <span>{kind} {contractDegree(signal.title)}</span>
                        <em className={`dec-side ${yes ? "dec-side-yes" : "dec-side-no"}`}>{side}</em>
                      </h3>
                      <p className="dec-station">
                        {signal.station_id} · {formatMarketDay(signal.target_date)} · Lectura <b>{reading}</b>
                      </p>
                      {href ? (
                        <a
                          className="dec-link"
                          href={href}
                          target="_blank"
                          rel="noopener noreferrer"
                          aria-label={`Abrir apuesta en Polymarket: ${betLabel} (nueva pestaña)`}
                        >
                          <span>{question}</span>
                          <ExternalLink size={13} strokeWidth={2} aria-hidden="true" />
                        </a>
                      ) : (
                        <p className="dec-link-off">{question}<span>Enlace no disponible</span></p>
                      )}
                    </div>
                  </div>

                  <div className="dec-figures">
                    <EdgeGauge probability={signal.model_probability} price={signal.ask_price} />
                    <dl>
                      <div><dt>Prob. del modelo</dt><dd>{percent(signal.model_probability)}%</dd></div>
                      <div><dt>Precio</dt><dd>{percent(signal.ask_price)}¢</dd></div>
                      <div>
                        <dt>Margen neto</dt>
                        <dd className={edge > 0 ? "text-win" : "text-muted"}>
                          {edge > 0 ? "+" : ""}{percent(signal.net_edge)}¢
                        </dd>
                      </div>
                    </dl>
                  </div>

                  <div className="dec-why">
                    <span className="dec-why-label">Motivos</span>
                    {shownReasons.length > 0 ? (
                      <ul className="dec-chips">
                        {shownReasons.map((reason, i) => (
                          <li key={`${reason}-${i}`} title={reason}>{reasonLabel(reason)}</li>
                        ))}
                      </ul>
                    ) : (
                      <p className="dec-why-text">Lectura {reading} en {signal.station_id}</p>
                    )}
                    {signal.reasons.length > 2 ? (
                      <details className="dec-more">
                        <summary>
                          Ver los {signal.reasons.length} motivos
                          <span className="dec-plus" aria-hidden />
                        </summary>
                        <ul>
                          {signal.reasons.map((reason, i) => (
                            <li key={`${reason}-${i}`} title={reason}>{reasonLabel(reason)}</li>
                          ))}
                        </ul>
                      </details>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ol>
        </div>
      )}
      {reasons.length > 0 && (
        <div className="dec-tally" aria-label="Motivos más frecuentes en todas las señales evaluadas">
          <p>Lo que más frena las entradas <span>· {signals.length} señales evaluadas</span></p>
          <ul>
            {reasons.map(({ code, label, count }) => (
              <li key={code}>{label} <b>{count}</b></li>
            ))}
          </ul>
        </div>
      )}
      {recent.length > 0 ? (
        <p className="dec-disclaimer">«Observa» indica margen positivo en una señal no autorizada. Una señal no equivale a una operación ejecutada.</p>
      ) : null}
    </section>
  );
}
