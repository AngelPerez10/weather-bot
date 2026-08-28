import { useCallback, useEffect, useRef, useState } from "react";
import { getHealth, getMarkets, getPaperAccount, getPaperPositions, getPaperSignals, getPaperTrades } from "@/lib/api";
import type { DiscoveredMarket, HealthResponse, PaperAccount, PaperClosedTrade, PaperPosition, PaperSignal } from "@/lib/types";

function localDateKey(date = new Date()) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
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

  const refreshHealth = useCallback(async () => {
    try {
      setHealth(await getHealth());
      setError(null);
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "No se puede consultar la API del VPS.",
      );
    }
  }, []);

  const refresh = useCallback(async () => {
    if (refreshInFlight.current) return;
    refreshInFlight.current = true;
    setRefreshing(true);
    try {
      const nextTargetDate = localDateKey();
      const [nextHealth, nextMarkets, nextAccount, nextPositions, nextTrades, nextSignals] =
        await Promise.all([
          getHealth(),
          getMarkets(nextTargetDate),
          getPaperAccount(),
          getPaperPositions(),
          getPaperTrades(),
          getPaperSignals(),
        ]);
      const todayMarkets = nextMarkets.filter(
        (market) => market.resolution_spec?.local_date === nextTargetDate,
      );
      setHealth(nextHealth);
      setMarkets(todayMarkets);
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
          : "No se puede consultar la API del VPS.",
      );
    } finally {
      refreshInFlight.current = false;
      setRefreshing(false);
      setLoading(false);
    }
  }, []);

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
