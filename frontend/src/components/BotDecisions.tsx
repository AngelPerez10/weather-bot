import { ExternalLink } from "lucide-react";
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

function percent(value: string | number): string {
  const number = Number(value);
  return Number.isFinite(number) ? (number * 100).toFixed(1) : "—";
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
  const marketById = new Map(markets.map((market) => [market.market_id, market]));
  const metaById = useGammaMarketMeta(
    recent.filter((signal) => !marketById.get(signal.market_id)?.slug)
      .map((signal) => signal.market_id),
  );

  return (
    <section className="boleto-decisions" aria-labelledby="bot-decisions-title">
      <div className="boleto-decisions-heading">
        <h2 id="bot-decisions-title">Lo que decide el bot</h2>
        <p className="boleto-heading-meta">Últimas señales · cada 60 s</p>
      </div>
      {recent.length === 0 ? (
        <p className="boleto-decisions-empty">Aún no hay señales evaluadas.</p>
      ) : (
        <div className="reason">
          <ol>
            {recent.map((signal, index) => {
              const verdict = botVerdict(signal);
              const lane = laneOf(signal.title);
              const kind = lane === "max" ? "máxima" : lane === "min" ? "mínima" : "temperatura";
              const title = `${signal.city} · ${kind} ${contractDegree(signal.title)} · ${signal.outcome === "Yes" ? "SÍ" : "NO"}`;
              const market = marketById.get(signal.market_id);
              const meta = metaById[signal.market_id];
              const href = polymarketMarketHref(
                market?.event_slug || meta?.eventSlug,
                market?.slug || meta?.slug,
              );
              // An accepted signal carries no reasons; show the reading that
              // backed it instead of an empty line.
              const why =
                signal.reasons.slice(0, 2).map(reasonLabel).join(" · ") ||
                `Lectura ${Number(signal.observed_extreme).toFixed(1)}°${signal.observed_unit} en ${signal.station_id}`;

              return (
                <li
                  key={signal.signal_id}
                  className="motion-safe:animate-enter"
                  style={{ animationDelay: `${index * 100}ms` }}
                >
                  <span className={`verdict ${verdictClasses[verdict]}`}>
                    {verdictLabels[verdict]}
                  </span>
                  <div className="decision-copy">
                    <div className="what" title={title}>{title}</div>
                    <p className="why">{why}</p>
                    {href ? (
                      <a
                        className="decision-market-link"
                        href={href}
                        target="_blank"
                        rel="noopener noreferrer"
                        aria-label={`Abrir en Polymarket: ${title}, ${signal.target_date} (nueva pestaña)`}
                      >
                        Abrir en Polymarket
                        <ExternalLink size={14} strokeWidth={2} aria-hidden="true" />
                      </a>
                    ) : (
                      <span className="decision-market-unavailable">Enlace no disponible</span>
                    )}
                  </div>
                  <div className="fig">
                    <div>p {percent(signal.model_probability)}%</div>
                    <div>{percent(signal.ask_price)}¢</div>
                  </div>
                </li>
              );
            })}
          </ol>
        </div>
      )}
      {reasons.length > 0 && (
        <div className="tally" aria-label="Motivos más frecuentes">
          {reasons.map(({ code, label, count }) => (
            <span key={code}>{label} <b>{count}</b></span>
          ))}
        </div>
      )}
    </section>
  );
}
