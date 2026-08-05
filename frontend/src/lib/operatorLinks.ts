/** Safe external links used by the sports watchlist. */

const SPORTS_LEAGUE_SLUGS = new Set([
  "ucl",
  "uel",
  "uwcl",
  "uecl",
  "epl",
  "lal",
  "bun",
  "sea",
  "fl1",
  "isa",
  "mls",
  "mxc",
  "bra",
  "arg",
  "col",
  "lib",
  "sud",
  "afc",
  "caf",
  "nba",
  "nfl",
  "mlb",
  "nhl",
]);

export function flashscoreMatchHref(
  matchIdOrUrl?: string | null,
  home?: string | null,
  away?: string | null,
  title?: string | null,
): string {
  const raw = matchIdOrUrl?.trim() || "";
  if (/^https?:\/\/[^/]*flashscore\./i.test(raw)) {
    return raw;
  }
  const id = raw.replace(/^fs:/i, "").trim();
  if (/^[A-Za-z0-9]{4,16}$/.test(id)) {
    // Short mid URLs 301 to the full SPA match page.
    return `https://www.flashscore.com/match/${encodeURIComponent(id)}/`;
  }

  void home;
  void away;
  void title;
  return "https://www.flashscore.com/";
}

/** @deprecated Prefer flashscoreMatchHref with a match id from the API. */
export function flashscoreSearchHref(
  home?: string | null,
  away?: string | null,
  title?: string | null,
): string {
  return flashscoreMatchHref(null, home, away, title);
}

/**
 * Build an openable Polymarket URL.
 * Sports game pages live under ``/sports/{league}/{slug}``, not ``/event/``.
 */
export function polymarketEventHref(queryOrUrl: string, slug?: string | null): string | null {
  const trimmed = queryOrUrl.trim();
  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const url = new URL(trimmed);
      if (!/(^|\.)polymarket\.com$/i.test(url.hostname)) return null;
      return url.toString();
    } catch {
      return null;
    }
  }

  const eventSlug = (slug || trimmed)
    .trim()
    .replace(/^\/+/, "")
    .replace(/^(?:es|en|fr|de|pt|ru)\/(?:sports|event)\//i, "")
    .replace(/^sports\//i, "")
    .replace(/^event\//i, "");
  if (!eventSlug) return null;

  // ``ucl/ucl-hbs-crv-2026-08-04`` already includes the league folder.
  if (eventSlug.includes("/")) {
    return `https://polymarket.com/sports/${eventSlug}`;
  }

  const league = eventSlug.split("-")[0]?.toLowerCase() || "";
  if (SPORTS_LEAGUE_SLUGS.has(league)) {
    return `https://polymarket.com/sports/${league}/${eventSlug}`;
  }

  return `https://polymarket.com/event/${eventSlug}`;
}
