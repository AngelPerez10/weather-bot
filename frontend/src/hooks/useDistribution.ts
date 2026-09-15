import { useEffect, useState } from "react";
import { getDistribution } from "@/lib/api";
import type { DistributionSnapshot } from "@/lib/types";

/** Polls /v1/distribution every 5s; the strategy's own ledger. */
export function useDistribution(): { snap: DistributionSnapshot | null; error: string | null } {
  const [snap, setSnap] = useState<DistributionSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const next = await getDistribution();
        if (alive) {
          setSnap(next);
          setError(null);
        }
      } catch (e) {
        if (alive) setError(e instanceof Error ? e.message : "sin respuesta");
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), 5_000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, []);
  return { snap, error };
}
