/**
 * Converts the public Polymarket question to a Spanish display label.
 *
 * This is presentation-only: market ids, slugs and the original title remain
 * untouched so searching and trading continue to use the provider's data.
 */

const MONTHS: Record<string, string> = {
  january: "enero",
  february: "febrero",
  march: "marzo",
  april: "abril",
  may: "mayo",
  june: "junio",
  july: "julio",
  august: "agosto",
  september: "septiembre",
  october: "octubre",
  november: "noviembre",
  december: "diciembre",
};

const CITIES: Record<string, string> = {
  "new york city": "Nueva York",
  nyc: "Nueva York",
  london: "Londres",
  paris: "París",
  munich: "Múnich",
  milan: "Milán",
  "mexico city": "Ciudad de México",
  "panama city": "Ciudad de Panamá",
  toronto: "Toronto",
  amsterdam: "Ámsterdam",
  tokyo: "Tokio",
  "hong kong": "Hong Kong",
  chicago: "Chicago",
  "los angeles": "Los Ángeles",
  la: "Los Ángeles",
};

export function localizeCityName(city: string): string {
  return CITIES[city.trim().toLocaleLowerCase()] ?? city.trim();
}

export type OutcomeKind = "yes" | "no" | "up" | "down" | "other";

/** Map Up/Down outcome labels for legacy rows still stored in paper state. */
export function outcomeKind(outcome: string | null | undefined): OutcomeKind {
  switch ((outcome ?? "").trim().toLocaleLowerCase()) {
    case "yes":
      return "yes";
    case "no":
      return "no";
    case "up":
      return "up";
    case "down":
      return "down";
    default:
      return "other";
  }
}

export function formatOutcomeLabel(outcome: string | null | undefined): string {
  const value = (outcome ?? "").trim();
  switch (outcomeKind(value)) {
    case "yes":
      return "SÍ";
    case "no":
      return "NO";
    case "up":
      return "Up";
    case "down":
      return "Down";
    default:
      return value || "—";
  }
}

function dateLabel(month: string, day: string, year?: string): string {
  const monthLabel = MONTHS[month.toLocaleLowerCase()] ?? month;
  return year ? `${day} de ${monthLabel} de ${year}` : `${day} de ${monthLabel}`;
}

/**
 * Collapse duplicated matchup prefixes from sports child markets.
 * e.g. "A vs B — A vs B: O/U 3.5" → "A vs B: O/U 3.5"
 */
export function cleanMarketTitle(title: string): string {
  const value = title.trim().replace(/\s+/g, " ");
  if (!value) return value;

  const parts = value.split(/\s+[—–]\s+/);
  if (parts.length >= 2) {
    const left = parts[0].trim();
    const right = parts.slice(1).join(" — ").trim();
    if (left && right.toLocaleLowerCase().startsWith(left.toLocaleLowerCase())) {
      return right;
    }
  }

  // "A vs B - A vs B: market" without an em dash
  const hyphenDup = value.match(
    /^(.+?\s+vs\.?\s+.+?)\s+[-–]\s+\1(?:\s*[:：]\s*(.+))?$/i,
  );
  if (hyphenDup) {
    return hyphenDup[2] ? `${hyphenDup[1]}: ${hyphenDup[2].trim()}` : hyphenDup[1];
  }

  return value;
}

/** Return a translated title, or the original when its shape is unknown. */
export function localizeMarketTitle(title: string): string {
  const value = cleanMarketTitle(title);
  if (!value || /(?:la\s+)?temperatura\s+(?:máxima|mínima)/i.test(value)) {
    return value;
  }

  const match = value.match(
    /^(?:will\s+the\s+)?(highest|lowest)\s+temperature\s+in\s+(.+?)\s+be\s+(.+?)\s+on\s+([A-Za-z]+)\s+(\d{1,2})(?:,?\s+(\d{4}))?\?$/i,
  );
  if (!match) return value;

  const [, direction, rawCity, rawValue, month, day, year] = match;
  const metric = direction.toLocaleLowerCase() === "highest" ? "máxima" : "mínima";
  const normalizedValue = rawValue.trim();
  const range = normalizedValue.match(/^between\s+(.+)$/i);
  const higher = normalizedValue.match(/^(.+?)\s+or\s+higher$/i);
  const lower = normalizedValue.match(/^(.+?)\s+or\s+below$/i);
  let predicate: string;
  if (range) {
    predicate = `estará entre ${range[1].trim()}`;
  } else if (higher) {
    predicate = `será de ${higher[1].trim()} o más`;
  } else if (lower) {
    predicate = `será de ${lower[1].trim()} o menos`;
  } else {
    predicate = `será de ${normalizedValue}`;
  }

  return `¿La temperatura ${metric} en ${localizeCityName(rawCity)} ${predicate} el ${dateLabel(month, day, year)}?`;
}
