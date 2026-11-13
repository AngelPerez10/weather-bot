/**
 * Polymarket website pages use the *event* slug after /event/.
 * A single market's slug (e.g. `…-on-september-10-2026-19c`) 404s as an
 * event path -- and for these weather markets the Gamma API returns an empty
 * `events` array, so there is usually no event slug to read.
 *
 * Every weather market slug is `<event slug>-<bucket>`, where the event slug
 * always ends at the `-on-<month>-<day>-<year>` date and the bucket (`19c`,
 * `90-91f`, `27c-or-higher`, …) follows. Truncating at the date recovers the
 * event slug the website actually serves.
 */
const WEATHER_EVENT_SLUG_RE =
  /^((?:highest|lowest)-temperature-in-[a-z0-9-]+-on-[a-z]+-\d{1,2}-\d{4})(?:-.+)?$/;

export function weatherEventSlug(marketSlug?: string | null): string | null {
  const match = (marketSlug || "").trim().match(WEATHER_EVENT_SLUG_RE);
  return match ? match[1] : null;
}

export function polymarketEventHref(
  eventSlug?: string | null,
  marketSlug?: string | null,
): string | null {
  // Prefer a real event slug if Gamma ever provides one; otherwise derive it
  // from the market slug. Never fall back to the bare market slug -- it 404s.
  const slug = (eventSlug || "").trim() || weatherEventSlug(marketSlug);
  if (!slug) return null;
  return `https://polymarket.com/event/${encodeURIComponent(slug)}`;
}

/** Open the event with the specific temperature bucket selected. */
export function polymarketMarketHref(
  eventSlug?: string | null,
  marketSlug?: string | null,
): string | null {
  const eventHref = polymarketEventHref(eventSlug, marketSlug);
  if (!eventHref) return null;
  const slug = (marketSlug || "").trim();
  return slug ? `${eventHref}/${encodeURIComponent(slug)}` : eventHref;
}
