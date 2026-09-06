/**
 * Polymarket's Gamma API is public and CORS-open (verified: `access-control-
 * allow-origin: *`), so the desk can fetch market art/slug straight from the
 * browser — no backend proxy needed. `market_id` is Gamma's own numeric
 * market id (see backend `discovery/gamma.py`: `market_id=str(payload["id"])`),
 * so `?id=` round-trips directly.
 */
export interface GammaMarketMeta {
  image: string | null;
  slug: string | null;
  eventSlug: string | null;
}

const GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets";

/**
 * The list endpoint's `?id=` filter silently drops some closed/resolved
 * markets (observed for settled weather markets); the single-resource path
 * `/markets/{id}` returns them reliably, open or closed. Use the path form.
 */

const cache = new Map<string, GammaMarketMeta | null>();
const inflight = new Map<string, Promise<GammaMarketMeta | null>>();

interface GammaMarketPayload {
  image?: string | null;
  icon?: string | null;
  slug?: string | null;
  events?: Array<{ slug?: string | null }>;
}

export function getGammaMarketMeta(marketId: string): Promise<GammaMarketMeta | null> {
  if (!marketId) return Promise.resolve(null);
  if (cache.has(marketId)) return Promise.resolve(cache.get(marketId) ?? null);
  const pending = inflight.get(marketId);
  if (pending) return pending;

  const promise = (async () => {
    try {
      const url = `${GAMMA_MARKETS_URL}/${encodeURIComponent(marketId)}`;
      const response = await fetch(url);
      if (!response.ok) throw new Error(`gamma ${response.status}`);
      const market = (await response.json()) as GammaMarketPayload;
      const meta: GammaMarketMeta | null = market
        ? {
            image: market.image || market.icon || null,
            slug: market.slug ?? null,
            eventSlug: market.events?.[0]?.slug ?? null,
          }
        : null;
      cache.set(marketId, meta);
      return meta;
    } catch {
      cache.set(marketId, null);
      return null;
    } finally {
      inflight.delete(marketId);
    }
  })();

  inflight.set(marketId, promise);
  return promise;
}
