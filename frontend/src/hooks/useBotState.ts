import { useCallback, useEffect, useRef, useState } from "react";
import {
  addSportsWatch,
  controlBot,
  getPnlHistory,
  getPositions,
  getSignals,
  getState,
  getTrades,
  removeSportsWatch,
  subscribeLiveSports,
} from "@/lib/api";
import type {
  BotState,
  ClosedTrade,
  DailyPnlHistory,
  DailyPnlTimestamps,
  LiveSportsPayload,
  PnlCurvePoint,
  Position,
  Signal,
} from "@/lib/types";

export function useBotState() {
  const [state, setState] = useState<BotState | null>(null);
  const [positions, setPositions] = useState<Position[]>([]);
  const [signals, setSignals] = useState<Signal[]>([]);
  const [trades, setTrades] = useState<ClosedTrade[]>([]);
  const [pnlHistory, setPnlHistory] = useState<DailyPnlHistory>({});
  const [pnlTimes, setPnlTimes] = useState<DailyPnlTimestamps>({});
  const [pnlCurve, setPnlCurve] = useState<PnlCurvePoint[]>([]);
  const [pnlLastTs, setPnlLastTs] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [controlling, setControlling] = useState(false);
  const [controlError, setControlError] = useState<string | null>(null);
  const [liveSportsConnected, setLiveSportsConnected] = useState(false);
  const refreshInFlight = useRef(false);
  const latestLiveSports = useRef<LiveSportsPayload | null>(null);

  const mergeLiveSports = useCallback(
    (current: BotState, live: LiveSportsPayload | null): BotState => {
      if (!live || !current.last_cycle) return current;
      return {
        ...current,
        last_cycle: {
          ...current.last_cycle,
          watchlist_matches: live.watchlist_matches,
        },
      };
    },
    [],
  );

  const refresh = useCallback(async () => {
    if (refreshInFlight.current) return;
    refreshInFlight.current = true;
    try {
      const [nextState, nextPositions, nextSignals, nextPnl, nextTrades] =
        await Promise.all([
          getState(),
          getPositions(),
          getSignals(),
          getPnlHistory(),
          getTrades().catch(() => [] as ClosedTrade[]),
        ]);
      setState(mergeLiveSports(nextState, latestLiveSports.current));
      setPositions(nextPositions);
      setSignals(nextSignals);
      setPnlHistory(nextPnl.daily);
      setPnlTimes(nextPnl.at);
      setPnlCurve(nextPnl.curve);
      setPnlLastTs(nextPnl.last_ts);
      setTrades(Array.isArray(nextTrades) ? nextTrades : []);
      setError(null);
    } catch {
      setError("No se puede hablar con el servidor del bot (puerto 8787).");
    } finally {
      refreshInFlight.current = false;
      setLoading(false);
    }
  }, [mergeLiveSports]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 1000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  useEffect(
    () =>
      subscribeLiveSports(
        (payload) => {
          latestLiveSports.current = payload;
          setState((current) => (current ? mergeLiveSports(current, payload) : current));
        },
        setLiveSportsConnected,
      ),
    [mergeLiveSports],
  );

  const control = useCallback(
    async (action: "start" | "pause") => {
      setControlling(true);
      setControlError(null);
      try {
        await controlBot(action);
        await refresh();
      } catch {
        setControlError(
          action === "start"
            ? "No se pudo iniciar el bot."
            : "No se pudo pausar el bot.",
        );
      } finally {
        setControlling(false);
      }
    },
    [refresh],
  );

  const addWatch = useCallback(
    async (query: string) => {
      const item = await addSportsWatch(query);
      // Unlock the input as soon as the POST succeeds.  A full dashboard
      // refresh can wait in the background and must not prevent adding the
      // next watched match.
      setState((current) =>
        current
          ? {
              ...current,
              sports_watchlist: [
                ...(current.sports_watchlist ?? []).filter((entry) => entry.id !== item.id),
                item,
              ],
            }
          : current,
      );
      void refresh();
    },
    [refresh],
  );

  const removeWatch = useCallback(
    async (id: string) => {
      await removeSportsWatch(id);
      setState((current) =>
        current
          ? {
              ...current,
              sports_watchlist: (current.sports_watchlist ?? []).filter((entry) => entry.id !== id),
            }
          : current,
      );
      void refresh();
    },
    [refresh],
  );

  return {
    state,
    positions,
    signals,
    trades,
    pnlHistory,
    pnlTimes,
    pnlCurve,
    pnlLastTs,
    error,
    loading,
    controlling,
    controlError,
    liveSportsConnected,
    control,
    addWatch,
    removeWatch,
    refresh,
  };
}
