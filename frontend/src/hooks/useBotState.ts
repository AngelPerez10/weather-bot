import { useCallback, useEffect, useRef, useState } from "react";
import { getHealth, getMarkets, getPaperAccount, getPaperPositions, getPaperSignals, getPaperTrades } from "@/lib/api";
import type { DiscoveredMarket, HealthResponse, PaperAccount, PaperClosedTrade, PaperPosition, PaperSignal } from "@/lib/types";

function localDateKey(date = new Date()) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

// The engine evaluates "today" in each market's own city timezone, not the
// browser's. A city far enough ahead of the browser (Wellington, Tokyo,
// Seoul...) can already be on tomorrow's calendar date while the browser is
// still on today's -- querying /v1/markets for only the browser's date then
// silently drops every such market from the panel, even while the engine is
// actively trading it (2026-09-21, user-reported: cities they knew were
// trading never showed up in "Mercados"). The reverse happens right after
// the browser's midnight for a city still finishing its previous day.
// Querying yesterday/today/tomorrow relative to the browser and merging
// covers the full timezone spread (UTC-12..UTC+14 is under 2 calendar days).
function adjacentLocalDateKeys(date = new Date()) {
  return [-1, 0, 1].map((offsetDays) => {
    const shifted = new Date(date);
    shifted.setDate(shifted.getDate() + offsetDays);
    return localDateKey(shifted);
  });
}

export function useBotState() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [markets, setMarkets] = useState<DiscoveredMarket[]>([]);
  const [account, setAccount] = useState<PaperAccount | null>(null);
  const [positions, setPositions] = useState<PaperPosition[]>([]);
  const [trades, setTrades] = useState<PaperClosedTrade[]>([]);
  const [signals, setSignals] = useState<PaperSignal[]>([]);
  const [targetDate, setTargetDate] = useState(() => localDateKey());
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const refreshInFlight = useRef(false);
  const portfolioRefreshInFlight = useRef(false);
  const catalogAdditions = useRef(0);

  const refreshHealth = useCallback(async () => {
    try {
      setHealth(await getHealth());
      setError(null);
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "No se puede consultar la API local.",
      );
    }
  }, []);

  const refresh = useCallback(async () => {
    if (refreshInFlight.current) return;
    refreshInFlight.current = true;
    setRefreshing(true);
    try {
      const nextTargetDate = localDateKey();
      const dateWindow = adjacentLocalDateKeys();
      const [nextHealth, marketsByDate, nextAccount, nextPositions, nextTrades, nextSignals] =
        await Promise.all([
          getHealth(),
          Promise.all(dateWindow.map((day) => getMarkets(day))),
          getPaperAccount(),
          getPaperPositions(),
          getPaperTrades(),
          getPaperSignals(),
        ]);
      // Merge the 3-day window and dedupe by market_id -- the same market can
      // come back from more than one day's query near a rollover.
      const mergedMarkets = new Map<string, DiscoveredMarket>();
      for (const dayMarkets of marketsByDate) {
        for (const market of dayMarkets) {
          mergedMarkets.set(market.market_id, market);
        }
      }
      setHealth(nextHealth);
      catalogAdditions.current = nextHealth.discovery.discovery_markets_added_early ?? 0;
      setMarkets(Array.from(mergedMarkets.values()));
      setAccount(nextAccount);
      // The trading engine evaluates "today" in each market's local timezone.
      // At night in Mexico, Asian and European positions can already belong to
      // the next calendar date, so filtering by the browser's date hides real
      // open exposure while the account correctly continues to count it.
      setPositions(nextPositions);
      setTrades(nextTrades);
      setSignals(nextSignals);
      setTargetDate(nextTargetDate);
      setUpdatedAt(new Date());
      setError(null);
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "No se puede consultar la API local.",
      );
    } finally {
      refreshInFlight.current = false;
      setRefreshing(false);
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const additions = health?.discovery.discovery_markets_added_early ?? 0;
    if (additions > catalogAdditions.current) void refresh();
  }, [health, refresh]);

  const refreshPortfolio = useCallback(async () => {
    if (portfolioRefreshInFlight.current) return;
    portfolioRefreshInFlight.current = true;
    try {
      const [nextAccount, nextPositions, nextTrades] = await Promise.all([
        getPaperAccount(),
        getPaperPositions(),
        getPaperTrades(),
      ]);
      setAccount(nextAccount);
      setPositions(nextPositions);
      setTrades(nextTrades);
      setUpdatedAt(new Date());
    } catch {
      // The next three-second poll retries automatically; discovery and health
      // keep their own user-facing error state.
    } finally {
      portfolioRefreshInFlight.current = false;
    }
  }, []);

  useEffect(() => {
    void refresh();
    const catalogTimer = window.setInterval(() => void refresh(), 60_000);
    const healthTimer = window.setInterval(() => void refreshHealth(), 5_000);
    const portfolioTimer = window.setInterval(() => void refreshPortfolio(), 3_000);
    return () => {
      window.clearInterval(catalogTimer);
      window.clearInterval(healthTimer);
      window.clearInterval(portfolioTimer);
    };
  }, [refresh, refreshHealth, refreshPortfolio]);

  return {
    health,
    markets,
    account,
    positions,
    trades,
    signals,
    targetDate,
    error,
    loading,
    refreshing,
    updatedAt,
    refresh,
  };
}
