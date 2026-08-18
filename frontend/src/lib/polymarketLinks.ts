/**
 * Polymarket website pages use the event slug after /event/.
 * Market slugs (e.g. …-15corbelow) 404 when used as event paths.
 */
export function polymarketEventHref(
  eventSlug?: string | null,
  marketSlug?: string | null,
): string | null {
  const slug = (eventSlug || marketSlug || "").trim();
  if (!slug) return null;
  return `https://polymarket.com/event/${encodeURIComponent(slug)}`;
}
