import type { PaperSignal } from "./types";

export function confidenceStep(probability: number | string): 1 | 2 | 3 | 4 | 5 {
  const value = Number(probability);
  // NaN fails every comparison, so test it first: a missing probability must
  // never render as the highest confidence.
  if (!Number.isFinite(value) || value < 0.80) return 1;
  if (value < 0.90) return 2;
  if (value < 0.95) return 3;
  if (value < 0.99) return 4;
  return 5;
}

export function signalForMarket(
  signals: PaperSignal[],
  marketId: string,
  outcome: "Yes" | "No" = "No",
): PaperSignal | undefined {
  return signals.find((signal) => signal.market_id === marketId && signal.outcome === outcome)
    ?? signals.find((signal) => signal.market_id === marketId);
}
