import { useEffect, useState } from "react";
import { getGammaMarketMeta, type GammaMarketMeta } from "@/lib/gamma";

/** Fetches Polymarket market art/slug for a small, deduped list of market ids. */
export function useGammaMarketMeta(marketIds: string[]) {
  const [metaById, setMetaById] = useState<Record<string, GammaMarketMeta | null>>({});

  useEffect(() => {
    const ids = Array.from(new Set(marketIds.filter(Boolean)));
    const missing = ids.filter((id) => !(id in metaById));
    if (missing.length === 0) return;

    let cancelled = false;
    void Promise.all(
      missing.map(async (id) => [id, await getGammaMarketMeta(id)] as const),
    ).then((entries) => {
      if (cancelled) return;
      setMetaById((prev) => {
        const next = { ...prev };
        for (const [id, meta] of entries) next[id] = meta;
        return next;
      });
    });

    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [marketIds.join(",")]);

  return metaById;
}
