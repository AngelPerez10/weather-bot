import type { PaperClosedTrade } from "@/lib/types";

/**
 * Closed-redeem display label: event-level title without the degree bucket.
 * "Will the highest temperature in Milan be 26°C on September 11?"
 * → "Highest Temperature in Milan on September 11"
 */
export function closedTradeEventLabel(trade: PaperClosedTrade): string {
  const city = (trade.city || "").trim() || cityFromTitle(trade.title) || "Unknown";
  const kind = /lowest|minimum/i.test(trade.title) ? "Lowest" : "Highest";
  const when = formatEventDay(trade.target_date) || dayFromTitle(trade.title);
  if (when) return `${kind} Temperature in ${city} on ${when}`;
  return `${kind} Temperature in ${city}`;
}

function formatEventDay(isoDate: string | null | undefined): string | null {
  if (!isoDate) return null;
  const parsed = new Date(`${isoDate}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return null;
  return new Intl.DateTimeFormat("en-US", {
    month: "long",
    day: "numeric",
  }).format(parsed);
}

function cityFromTitle(title: string): string | null {
  const match = title.match(
    /(?:highest|lowest)\s+temperature\s+in\s+(.+?)\s+be\b/i,
  );
  return match?.[1]?.trim() || null;
}

function dayFromTitle(title: string): string | null {
  const match = title.match(/\bon\s+([A-Za-z]+\s+\d{1,2})(?:\??)?\s*$/i);
  return match?.[1]?.trim() || null;
}
