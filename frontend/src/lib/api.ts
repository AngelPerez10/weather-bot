import type {
  BotEvent,
  BotState,
  BotStatus,
  ClosedTrade,
  ForwardTestReport,
  LiveSportsPayload,
  PaperOrder,
  PnlHistoryPayload,
  Position,
  ReadinessReport,
  Signal,
  SportsWatchItem,
} from "./types";

const BASE = import.meta.env.VITE_API_URL?.replace(/\/$/, "") ?? "";
const DASHBOARD_TOKEN = import.meta.env.VITE_DASHBOARD_TOKEN?.trim() ?? "";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (DASHBOARD_TOKEN) {
    headers.set("X-Dashboard-Token", DASHBOARD_TOKEN);
  }
  const timeoutMs = 12_000;
  const controller = new AbortController();
  const externalAbort = init?.signal;
  const onExternalAbort = () => controller.abort();
  if (externalAbort) {
    if (externalAbort.aborted) controller.abort();
    else externalAbort.addEventListener("abort", onExternalAbort, { once: true });
  }
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(`${BASE}${path}`, {
      ...init,
      headers,
      signal: controller.signal,
    });
    if (!response.ok) {
      let detail = `API ${response.status}`;
      try {
        const payload = (await response.json()) as { detail?: unknown };
        if (typeof payload.detail === "string" && payload.detail.trim()) {
          detail = payload.detail.trim();
        }
      } catch {
        /* keep status fallback */
      }
      throw new Error(detail);
    }
    return response.json() as Promise<T>;
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw new Error("El bot no respondió a tiempo. Revisa el túnel/API y reintenta.");
    }
    throw err;
  } finally {
    window.clearTimeout(timer);
    if (externalAbort) externalAbort.removeEventListener("abort", onExternalAbort);
  }
}

/** Calendar day in America/Mexico_City (YYYY-MM-DD). */
function mexicoDayKey(tsSeconds: number): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/Mexico_City",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date(tsSeconds * 1000));
}

function normalizePnlHistory(raw: unknown): PnlHistoryPayload {
  if (
    raw &&
    typeof raw === "object" &&
    "daily" in raw &&
    typeof (raw as PnlHistoryPayload).daily === "object"
  ) {
    const payload = raw as PnlHistoryPayload;
    const curve = Array.isArray(payload.curve)
      ? payload.curve
          .map((row) => {
            const ts = Number(row.ts) || 0;
            const day = ts > 0 ? mexicoDayKey(ts) : String(row.day || "");
            return {
              ts,
              pnl: Number(row.pnl) || 0,
              cumulative: Number(row.cumulative) || 0,
              day,
              outcome: row.outcome ? String(row.outcome) : undefined,
              market_id: row.market_id ? String(row.market_id) : undefined,
            };
          })
          .filter((row) => row.ts > 0)
          .sort((a, b) => a.ts - b.ts)
      : [];
    // Prefer curve timestamps so a stale UTC daily map cannot paint Sunday early.
    const daily: Record<string, number> = {};
    const at: Record<string, number> = {};
    if (curve.length > 0) {
      for (const point of curve) {
        daily[point.day] = (daily[point.day] ?? 0) + point.pnl;
        at[point.day] = Math.max(at[point.day] ?? 0, point.ts);
      }
    } else {
      for (const [day, value] of Object.entries(payload.daily ?? {})) {
        daily[day] = Number(value) || 0;
      }
      for (const [day, value] of Object.entries(payload.at ?? {})) {
        at[day] = Number(value) || 0;
      }
    }
    return {
      daily,
      at,
      last_ts: Number(payload.last_ts) || 0,
      curve,
    };
  }
  // Legacy flat map: { "2026-07-29": 12.5 }
  if (raw && typeof raw === "object") {
    return {
      daily: raw as Record<string, number>,
      at: {},
      last_ts: 0,
      curve: [],
    };
  }
  return { daily: {}, at: {}, last_ts: 0, curve: [] };
}

export const getState = () => request<BotState>("/api/state");
export const getLiveSports = () => request<LiveSportsPayload>("/api/live-sports");
export function subscribeLiveSports(
  onUpdate: (payload: LiveSportsPayload) => void,
  onConnectionChange?: (connected: boolean) => void,
): () => void {
  const source = new EventSource(`${BASE}/api/live-sports/stream`);
  source.onopen = () => onConnectionChange?.(true);
  source.onerror = () => onConnectionChange?.(false);
  const handleSports = (event: Event) => {
    try {
      onUpdate(JSON.parse((event as MessageEvent<string>).data) as LiveSportsPayload);
    } catch {
      // Ignore a malformed event. The regular state refresh remains the
      // safety net and EventSource reconnects automatically.
    }
  };
  source.addEventListener("sports", handleSports);
  return () => {
    source.removeEventListener("sports", handleSports);
    source.close();
  };
}
export const getPositions = () => request<Position[]>("/api/positions");
export const getOrders = () => request<PaperOrder[]>("/api/orders");
export const getSignals = () => request<Signal[]>("/api/signals?limit=40");
export const getEvents = () => request<BotEvent[]>("/api/events?limit=80");
export const getTrades = () => request<ClosedTrade[]>("/api/trades");
export const getPnlHistory = async () =>
  normalizePnlHistory(await request<unknown>("/api/pnl/history"));
export const getReadiness = () => request<ReadinessReport>("/api/readiness");
export const getForwardTest = () =>
  request<ForwardTestReport>("/api/forward-test");
export const controlBot = (action: "start" | "pause") =>
  request<{ status: BotStatus }>(`/api/control/${action}`, { method: "POST" });
export const getSportsWatchlist = () => request<SportsWatchItem[]>("/api/watchlist");
export const addSportsWatch = (query: string) =>
  request<SportsWatchItem>("/api/watchlist", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ query }),
  });
export const removeSportsWatch = (id: string) =>
  request<{ removed: boolean }>(`/api/watchlist/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
