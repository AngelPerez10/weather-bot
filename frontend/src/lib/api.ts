import type {
  DiscoveredMarket,
  DistributionSnapshot,
  HealthResponse,
  ResolutionSpec,
  ShadowProposal,
  PaperAccount,
  PaperClosedTrade,
  PaperPosition,
  PaperSignal,
} from "./types";

const BASE = import.meta.env.VITE_API_URL?.replace(/\/$/, "") ?? "";

async function request<T>(path: string, signal?: AbortSignal): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal?.aborted) controller.abort();
  else signal?.addEventListener("abort", abort, { once: true });
  const timer = window.setTimeout(() => controller.abort(), 20_000);

  try {
    const response = await fetch(`${BASE}${path}`, { signal: controller.signal });
    if (!response.ok) {
      let detail = `API ${response.status}`;
      try {
        const payload = (await response.json()) as { detail?: unknown };
        if (typeof payload.detail === "string" && payload.detail.trim()) {
          detail = payload.detail.trim();
        }
      } catch {
        // Keep the status fallback when the body is not JSON.
      }
      throw new Error(detail);
    }
    return response.json() as Promise<T>;
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw new Error("La API no respondió a tiempo. Revisa el túnel SSH.");
    }
    throw error;
  } finally {
    window.clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

export const getHealth = (signal?: AbortSignal) =>
  request<HealthResponse>("/healthz", signal);

export const getMarkets = (localDate: string, signal?: AbortSignal) =>
  request<DiscoveredMarket[]>(
    `/v1/markets?local_date=${encodeURIComponent(localDate)}`,
    signal,
  );

export const getResolutionSpec = (marketId: string, signal?: AbortSignal) =>
  request<ResolutionSpec>(
    `/v1/markets/${encodeURIComponent(marketId)}/resolution-spec`,
    signal,
  );

export const getShadowProposals = (signal?: AbortSignal) =>
  request<ShadowProposal[]>("/v1/shadow-proposals", signal);

export const getPaperAccount = (signal?: AbortSignal) =>
  request<PaperAccount>("/v1/paper/account", signal);

export const getPaperPositions = (signal?: AbortSignal) =>
  request<PaperPosition[]>("/v1/paper/positions", signal);

export const getPaperTrades = (signal?: AbortSignal) =>
  request<PaperClosedTrade[]>("/v1/paper/trades", signal);

export const getPaperSignals = (signal?: AbortSignal) =>
  request<PaperSignal[]>("/v1/paper/signals", signal);

export function getDistribution(signal?: AbortSignal): Promise<DistributionSnapshot> {
  return request<DistributionSnapshot>("/v1/distribution", signal);
}

