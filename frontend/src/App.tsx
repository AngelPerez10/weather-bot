import { ClosedTradesTable } from "@/components/ClosedTradesTable";
import { AviationWarning, DiagnosticsPanel } from "@/components/DiagnosticsPanel";
import { PerformanceCalendar } from "@/components/PerformanceCalendar";
import { PnlChart } from "@/components/PnlChart";
import { PnlStrip } from "@/components/PnlStrip";
import { PositionsPanel } from "@/components/PositionsPanel";
import { SkyBackdrop } from "@/components/SkyBackdrop";
import { StationHeader } from "@/components/StationHeader";
import { WeatherMarketsPanel } from "@/components/WeatherMarketsPanel";
import { useBotState } from "@/hooks/useBotState";
import { useTheme } from "@/hooks/useTheme";
import { buildPnlFromTrades } from "@/lib/pnlHistory";
import { CloudSun, RefreshCw } from "lucide-react";
import { useMemo } from "react";

export default function App() {
  const bot = useBotState();
  const { theme, toggle } = useTheme();
  const pnl = useMemo(() => buildPnlFromTrades(bot.trades), [bot.trades]);
  const timezoneByMarketId = useMemo(() => {
    const map: Record<string, string | null | undefined> = {};
    for (const market of bot.markets) {
      map[market.market_id] = market.resolution_spec?.timezone ?? null;
    }
    return map;
  }, [bot.markets]);

  return (
    <>
      <StationHeader
        health={bot.health}
        offline={Boolean(bot.error)}
        theme={theme}
        onToggleTheme={toggle}
        loading={bot.refreshing}
        updatedAt={bot.updatedAt}
        onRefresh={() => void bot.refresh()}
      />
      <SkyBackdrop theme={theme} />
      <main className="boleto-shell">
        <div id="section-control" className="boleto-anchor">
          <PnlStrip account={bot.account} positions={bot.positions} health={bot.health} />
          {!bot.error && <AviationWarning
            blocked={bot.health?.discovery.paper_awc_blocked_seconds}
            retry={bot.health?.discovery.paper_awc_retry_seconds}
          />}
        </div>

        {bot.error && (
          <div
            className="boleto-api-error"
            role="alert"
          >
            <strong className="font-semibold">No hay conexión con Weather Trader.</strong>{" "}
            {bot.error} Arranca el bot en esta PC (backend\scripts\run-local.ps1) y recarga.
          </div>
        )}

        <PositionsPanel
          positions={bot.positions}
          account={bot.account}
          signals={bot.signals}
          timezoneByMarketId={timezoneByMarketId}
        />
        <div className="boleto-ops">
          <WeatherMarketsPanel markets={bot.markets} signals={bot.signals} targetDate={bot.targetDate} />
          <div className="boleto-perf">
            <PnlChart
              history={pnl.daily}
              curve={pnl.curve}
              dayTimes={pnl.at}
              lastTs={pnl.lastTs}
              wins={bot.account?.wins ?? 0}
              losses={bot.account?.losses ?? 0}
            />
            <PerformanceCalendar history={pnl.daily} />
          </div>
        </div>
        <DiagnosticsPanel refreshing={bot.refreshing} />
        <div id="section-history" className="boleto-anchor">
          <ClosedTradesTable trades={bot.trades} />
        </div>

        <footer className="boleto-footer">
          <span className="inline-flex min-w-0 items-start gap-1.5">
            <CloudSun size={12} strokeWidth={1.5} className="icon-muted mt-0.5 shrink-0" aria-hidden />
            Weather desk · apuestas de hoy · paper/shadow
          </span>
          <span className="inline-flex min-w-0 items-start gap-1.5">
            <RefreshCw
              size={12}
              strokeWidth={1.5}
              className={`icon-muted mt-0.5 shrink-0 ${bot.refreshing ? "motion-safe:animate-spin" : ""}`}
              aria-hidden
            />
            {bot.loading ? "Cargando…" : "Salud 5 s · mercados 60 s"}
          </span>
          <span className="inline-flex min-w-0 items-start gap-1.5">
            <a
              className="underline decoration-current/30 underline-offset-2 hover:decoration-current"
              href="https://gamma-api.polymarket.com/"
              target="_blank"
              rel="noreferrer"
            >
              Gamma
            </a>
            <span aria-hidden>/</span>
            <a
              className="underline decoration-current/30 underline-offset-2 hover:decoration-current"
              href="https://aviationweather.gov/data/api/"
              target="_blank"
              rel="noreferrer"
            >
              Aviation Weather
            </a>
          </span>
        </footer>
      </main>
    </>
  );
}
