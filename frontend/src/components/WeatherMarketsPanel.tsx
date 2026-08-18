import { useMemo, useState } from "react";
import type { DiscoveredMarket } from "@/lib/types";
import { MapPin, RadioTower, Search, ThermometerSun } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";

function formatTargetDate(value: string) {
  const parsed = new Date(`${value}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return value;
  return new Intl.DateTimeFormat("es-MX", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
  }).format(parsed);
}

function sourceHost(url: string | null | undefined): string {
  if (!url) return "Sin confirmar";
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

export function WeatherMarketsPanel({
  markets,
  targetDate,
}: {
  markets: DiscoveredMarket[];
  targetDate: string;
}) {
  const [query, setQuery] = useState("");
  const filtered = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase("es");
    if (!needle) return markets;
    return markets.filter((market) => {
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
  }, [markets, query]);
  const visible = filtered.slice(0, 80);
  const tradeable = markets.filter((m) => m.resolution_spec?.trade_allowed).length;

  return (
    <section
      className="station-panel motion-safe:animate-rise overflow-hidden"
      aria-labelledby="watched-bets-title"
    >
      <div className="flex flex-col gap-4 border-b border-ink/8 px-4 py-4 sm:flex-row sm:items-end sm:justify-between sm:px-5 dark:border-white/8">
        <div className="flex min-w-0 items-start gap-3">
          <IconBadge icon={ThermometerSun} className="mt-0.5" />
          <div className="min-w-0">
            <p className="label-mono m-0">Boletín del día</p>
            <h2 id="watched-bets-title" className="font-tape m-0 mt-1 text-2xl sm:text-3xl">
              Mercados de temperatura
            </h2>
            <p className="plain m-0 mt-1 text-sm capitalize">
              {formatTargetDate(targetDate)}
              <span className="mx-1.5 text-muted dark:text-muted-inv" aria-hidden>
                ·
              </span>
              <span className="normal-case">
                {markets.length.toLocaleString("es-MX")} vigilados
                {tradeable > 0
                  ? ` · ${tradeable.toLocaleString("es-MX")} listos`
                  : ""}
              </span>
            </p>
          </div>
        </div>
        <label className="flex min-w-0 items-center gap-2 border-2 border-ink/12 bg-white/50 px-3 py-2.5 sm:w-80 dark:border-white/12 dark:bg-white/[0.04]">
          <Search size={15} className="icon-muted shrink-0" aria-hidden />
          <span className="sr-only">Buscar mercado</span>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Ciudad, estación o pregunta"
            className="min-w-0 flex-1 border-0 bg-transparent text-base outline-none placeholder:text-muted/70 dark:placeholder:text-muted-inv/70"
          />
        </label>
      </div>

      {visible.length === 0 ? (
        <p className="plain m-0 px-5 py-12 text-center">
          {markets.length === 0
            ? `No hay mercados de temperatura para ${targetDate}.`
            : "Ningún mercado coincide con esa búsqueda."}
        </p>
      ) : (
        <ul className="m-0 grid max-h-[36rem] list-none grid-cols-1 gap-px overflow-auto bg-ink/10 p-0 lg:grid-cols-2 dark:bg-white/10">
          {visible.map((market) => {
            const spec = market.resolution_spec;
            const allowed = Boolean(spec?.trade_allowed);
            const station =
              [spec?.station_id, spec?.station_name].filter(Boolean).join(" · ") ||
              "Estación sin confirmar";

            return (
              <li key={market.market_id} className="min-w-0 bg-frost/90 dark:bg-frost-dark/90">
                <article className="flex h-full flex-col gap-3 px-4 py-4 sm:px-5">
                  <header className="flex items-start gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`chip inline-flex items-center border px-2 py-0.5 ${
                            allowed
                              ? "border-edge/35 bg-edge/10 text-edge dark:border-edge-dark/40 dark:bg-edge-dark/15 dark:text-edge-dark"
                              : "border-warm/35 bg-warm/10 text-warm dark:border-warm-dark/40 dark:bg-warm-dark/15 dark:text-warm-dark"
                          }`}
                        >
                          {allowed ? "Lista" : "No trade"}
                        </span>
                        <span className="inline-flex min-w-0 items-center gap-1.5 font-tape text-xl leading-tight tracking-wide">
                          <MapPin size={14} className="icon-accent shrink-0" aria-hidden />
                          <span className="truncate">{spec?.city || "Ciudad desconocida"}</span>
                        </span>
                      </div>
                      <p className="m-0 mt-2 break-words text-base font-medium leading-snug text-ink/90 dark:text-ink-inv/90">
                        {market.question}
                      </p>
                    </div>
                  </header>

                  <dl className="m-0 grid grid-cols-2 gap-3 dark:border-white/10">
                    <div className="min-w-0">
                      <dt className="label-mono m-0 flex items-center gap-1.5">
                        <RadioTower size={12} className="icon-muted" aria-hidden />
                        Estación
                      </dt>
                      <dd className="plain m-0 mt-1 break-words font-semibold" title={station}>
                        {station}
                      </dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="label-mono m-0">Fuente</dt>
                      <dd
                        className="plain m-0 mt-1 truncate font-semibold"
                        title={spec?.resolution_source ?? ""}
                      >
                        {sourceHost(spec?.resolution_source)}
                      </dd>
                    </div>
                  </dl>
                </article>
              </li>
            );
          })}
        </ul>
      )}

      {filtered.length > visible.length ? (
        <p className="plain m-0 border-t border-ink/8 px-5 py-3 text-center text-sm dark:border-white/8">
          Mostrando 80 de {filtered.length.toLocaleString("es-MX")} mercados de hoy.
        </p>
      ) : null}
    </section>
  );
}
