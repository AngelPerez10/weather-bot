import { BotControls } from "@/components/BotControls";
import { ClosedTradesTable } from "@/components/ClosedTradesTable";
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

  return (
    <>
      <SkyBackdrop theme={theme} />
      <div className="desk-shell relative z-10 min-h-dvh">
        <StationHeader
          health={bot.health}
          offline={Boolean(bot.error)}
          theme={theme}
          onToggleTheme={toggle}
        />

        {bot.error && (
          <div
            className="motion-safe:animate-rise mt-4 border-2 border-warm/40 bg-warm/10 px-3 py-3 text-sm sm:px-4 dark:border-warm-dark/50 dark:bg-warm-dark/15"
            role="alert"
          >
            <strong className="font-semibold">No hay conexión con Weather Trader.</strong>{" "}
            {bot.error} Abre el túnel local al puerto 8080 y recarga.
          </div>
        )}

        <BotControls
          health={bot.health}
          offline={Boolean(bot.error)}
          loading={bot.refreshing}
          updatedAt={bot.updatedAt}
          onRefresh={() => void bot.refresh()}
        />

        <div className="mt-4 space-y-3 sm:mt-6 sm:space-y-5">
          <PnlStrip account={bot.account} />
          {/* Markets and open bets read together: what the desk is watching
              beside what it actually holds. */}
          <div className="grid grid-cols-1 gap-3 sm:gap-5 lg:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)] lg:items-start">
            <WeatherMarketsPanel
              markets={bot.markets}
              signals={bot.signals}
              targetDate={bot.targetDate}
            />
            <PositionsPanel positions={bot.positions} account={bot.account} />
          </div>
          <ClosedTradesTable trades={bot.trades} />
          <div className="grid grid-cols-1 gap-3 sm:gap-5 lg:grid-cols-[minmax(0,0.85fr)_minmax(0,1.35fr)] lg:items-stretch lg:min-h-[24rem]">
            <PerformanceCalendar history={pnl.daily} />
            <PnlChart
              history={pnl.daily}
              curve={pnl.curve}
              dayTimes={pnl.at}
              lastTs={pnl.lastTs}
              wins={bot.account?.wins ?? 0}
              losses={bot.account?.losses ?? 0}
            />
          </div>
        </div>

        <footer className="mt-6 flex min-w-0 flex-col gap-2 border-t-2 border-ink/12 pt-4 text-[0.95rem] uppercase tracking-[0.08em] text-muted sm:mt-8 sm:flex-row sm:flex-wrap sm:justify-between dark:border-white/10 dark:text-muted-inv">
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
      </div>
    </>
  );
}
