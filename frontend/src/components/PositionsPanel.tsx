import type { Position, Signal } from "@/lib/types";
import {
  formatOutcomeLabel,
  localizeCityName,
  localizeMarketTitle,
  outcomeKind,
} from "@/lib/marketText";
import { BriefcaseBusiness } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";

function formatUsd(n: number, signed = false): string {
  const sign = signed ? (n >= 0 ? "+" : "−") : n < 0 ? "−" : "";
  const abs = Math.abs(n);
  if (abs >= 10_000) return `${sign}$${(abs / 1000).toFixed(1)}k`;
  if (abs >= 1000) return `${sign}$${(abs / 1000).toFixed(2)}k`;
  return `${sign}$${abs.toFixed(2)}`;
}

function formatDay(day: string): string {
  if (!day || day === "—") return "";
  const parsed = new Date(`${day}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return day;
  return parsed.toLocaleDateString("es-MX", { day: "numeric", month: "short" });
}

function isHexId(value: string): boolean {
  return /^0x[0-9a-f]{20,}$/i.test(value.trim());
}

function enrichPosition(p: Position, signals: Signal[]) {
  const match = signals.find((s) => s.market_id === p.market_id);
  const city =
    (p.city && p.city !== "—" ? p.city : null) ||
    (match?.city && match.city !== "—" ? match.city : null);
  const day =
    (p.day && p.day !== "—" ? p.day : null) ||
    (match?.day && match.day !== "—" ? match.day : null);
  const titleRaw =
    (p.title && !isHexId(p.title) ? p.title : null) ||
    (match?.title && !isHexId(match.title) ? match.title : null);
  const headline = city
    ? localizeCityName(city)
    : titleRaw
      ? localizeMarketTitle(titleRaw)
      : "Mercado sin nombre";
  const localizedTitle = titleRaw ? localizeMarketTitle(titleRaw) : null;
  const detail = localizedTitle && city && localizedTitle.toLowerCase() !== city.toLowerCase()
    ? localizedTitle
    : null;
  return { city, day, headline, detail };
}

function daySortKey(day: string | null | undefined): number {
  if (!day || day === "—") return Number.POSITIVE_INFINITY; // sin fecha → al final
  const ts = new Date(`${day}T12:00:00`).getTime();
  return Number.isNaN(ts) ? Number.POSITIVE_INFINITY : ts;
}

/** Extrae YYYY-MM-DD del título si el campo day falta. */
function dayFromTitle(title: string | null | undefined): string | null {
  if (!title) return null;
  const en = title.match(
    /\bon\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})(?:,?\s+(\d{4}))?/i,
  );
  if (en) {
    const months: Record<string, string> = {
      january: "01",
      february: "02",
      march: "03",
      april: "04",
      may: "05",
      june: "06",
      july: "07",
      august: "08",
      september: "09",
      october: "10",
      november: "11",
      december: "12",
    };
    const month = months[en[1].toLowerCase()];
    const day = en[2].padStart(2, "0");
    const year = en[3] ?? String(new Date().getFullYear());
    return `${year}-${month}-${day}`;
  }
  const es = title.match(
    /\bel\s+(\d{1,2})\s+de\s+(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre)(?:\s+de\s+(\d{4}))?/i,
  );
  if (es) {
    const months: Record<string, string> = {
      enero: "01",
      febrero: "02",
      marzo: "03",
      abril: "04",
      mayo: "05",
      junio: "06",
      julio: "07",
      agosto: "08",
      septiembre: "09",
      octubre: "10",
      noviembre: "11",
      diciembre: "12",
    };
    const day = es[1].padStart(2, "0");
    const month = months[es[2].toLowerCase()];
    const year = es[3] ?? String(new Date().getFullYear());
    return `${year}-${month}-${day}`;
  }
  return null;
}

function resolveDay(p: Position, signals: Signal[]): string | null {
  const meta = enrichPosition(p, signals);
  return meta.day ?? dayFromTitle(p.title) ?? dayFromTitle(meta.detail);
}

export function PositionsPanel({
  positions,
  signals,
}: {
  positions: Position[];
  signals: Signal[];
}) {
  // Fecha del mercado más cercana primero (29 jul → 30 jul → 31 jul).
  const open = positions
    .filter((p) => p.status === "open" && p.shares > 0)
    .slice()
    .sort((a, b) => {
      const dayA = daySortKey(resolveDay(a, signals));
      const dayB = daySortKey(resolveDay(b, signals));
      if (dayA !== dayB) return dayA - dayB;
      return (b.last_entry_ts ?? 0) - (a.last_entry_ts ?? 0);
    });
  const deployed = open.reduce((s, p) => s + p.usd_deployed, 0);
  const arbLegs = open.filter((p) => p.category?.startsWith("arb_")).length;
  const directBets = open.length - arbLegs;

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
            <h2 className="section-title">
              Todas las apuestas abiertas
            </h2>
            <p className="plain mt-2 m-0">
              Incluye apuestas deportivas y cada pierna YES/NO de los paquetes underround.
              Al resolver, cada acción paga $0 o $1.
            </p>
          </div>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        <div className="sticky top-0 z-10 flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 border-b border-ink/6 bg-frost/90 px-4 py-2.5 backdrop-blur-sm sm:px-5 dark:border-white/6 dark:bg-frost-dark/90">
          <p className="label-mono m-0">Abiertas ahora</p>
          <p className="m-0 text-sm tabular-nums text-muted dark:text-muted-inv">
            {open.length} · {formatUsd(deployed)} en juego
          </p>
          {open.length > 0 ? (
            <p className="m-0 basis-full text-xs text-muted dark:text-muted-inv">
              {directBets} directas · {arbLegs} piernas underround
            </p>
          ) : null}
        </div>

        {open.length === 0 ? (
          <p className="m-0 px-4 py-4 plain text-sm sm:px-5">Ninguna posición abierta.</p>
        ) : (
          <ul className="m-0 grid list-none grid-cols-1 gap-px bg-ink/8 p-0 md:grid-cols-2 dark:bg-white/8">
            {open.map((p, i) => {
              const meta = enrichPosition(p, signals);
              const payout = p.shares;
              const profit = Math.max(0, p.shares - p.usd_deployed);
              const cents = Math.round(p.avg_price * 100);
              const kind = outcomeKind(p.outcome);
              const positive = kind === "yes" || kind === "up";
              const isArbLeg = p.category?.startsWith("arb_") ?? false;
              const isMlbArb = p.category === "arb_mlb";
              return (
                <li
                  key={`${p.market_id}-${p.outcome}`}
                  className="bg-frost/80 px-4 py-3.5 motion-safe:animate-rise sm:px-5 dark:bg-frost-dark/80"
                  style={{ animationDelay: `${200 + i * 35}ms` }}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        {isArbLeg ? (
                          <span className="inline-flex items-center rounded bg-sky-500/15 px-1.5 py-0.5 text-xs font-semibold tracking-wide text-sky-700 dark:text-sky-300">
                            {isMlbArb ? "MLB UNDERROUND" : "UNDERROUND"}
                          </span>
                        ) : null}
                        <span
                          className={`inline-flex items-center rounded px-1.5 py-0.5 text-sm font-semibold tracking-wide ${
                            positive
                              ? "bg-edge/15 text-edge dark:bg-edge-dark/20 dark:text-edge-dark"
                              : "bg-warm/15 text-warm dark:bg-warm-dark/20 dark:text-warm-dark"
                          }`}
                        >
                          {formatOutcomeLabel(p.outcome)}
                        </span>
                        <span className="break-words font-tape text-xl leading-tight">
                          {meta.headline}
                        </span>
                        {meta.day ? (
                          <span className="text-sm tabular-nums text-muted dark:text-muted-inv">
                            {formatDay(meta.day)}
                          </span>
                        ) : null}
                      </div>
                      {meta.detail ? (
                        <p className="m-0 mt-1.5 break-words text-sm leading-snug text-muted dark:text-muted-inv">
                          {meta.detail}
                        </p>
                      ) : null}
                      {p.station_id ? (
                        <p className="m-0 mt-1 text-sm leading-snug text-muted dark:text-muted-inv">
                          Mercado: {p.station_name ?? p.station_id}
                        </p>
                      ) : null}
                    </div>
                  </div>

                  <div className="mt-3 grid grid-cols-1 gap-3 min-[340px]:grid-cols-2">
                    <div>
                      <p className="label-mono m-0">Pagaste</p>
                      <p className="m-0 mt-1 font-tape text-2xl tabular-nums">
                        {formatUsd(p.usd_deployed)}
                      </p>
                      <p className="m-0 mt-1 text-sm text-muted dark:text-muted-inv">
                        a {cents}¢ · {Math.max(1, Math.round(p.shares))} acciones
                        {p.entries > 1 ? ` · ${p.entries} entradas` : ""}
                      </p>
                    </div>
                    <div>
                      <p className="label-mono m-0">Si aciertas</p>
                      <p className="m-0 mt-1 font-tape text-2xl tabular-nums text-edge dark:text-edge-dark">
                        {formatUsd(profit, true)}
                      </p>
                      <p className="m-0 mt-1 text-sm text-muted dark:text-muted-inv">
                        cobras {formatUsd(payout)}
                      </p>
                    </div>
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
