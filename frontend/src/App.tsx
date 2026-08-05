import { ArbMonitorPanel } from "@/components/ArbMonitorPanel";
import { BotControls } from "@/components/BotControls";
import { ClosedTradesTable } from "@/components/ClosedTradesTable";
import { PerformanceCalendar } from "@/components/PerformanceCalendar";
import { PnlChart } from "@/components/PnlChart";
import { PnlStrip } from "@/components/PnlStrip";
import { PositionsPanel } from "@/components/PositionsPanel";
import { SkyBackdrop } from "@/components/SkyBackdrop";
import { StationHeader } from "@/components/StationHeader";
import { SportsWatchlistPanel } from "@/components/SportsWatchlistPanel";
import { useBotState } from "@/hooks/useBotState";
import { useTheme } from "@/hooks/useTheme";
import { Eye, RefreshCw } from "lucide-react";

export default function App() {
  const bot = useBotState();
  const { theme, toggle } = useTheme();

  return (
    <>
      <SkyBackdrop theme={theme} />
      <div className="desk-shell relative min-h-dvh">
        <StationHeader
          state={bot.state}
          offline={Boolean(bot.error)}
          theme={theme}
          onToggleTheme={toggle}
        />

        {bot.error && (
          <div
            className="motion-safe:animate-rise mt-4 border-2 border-warm/40 bg-warm/10 px-3 py-3 text-sm sm:px-4 dark:border-warm-dark/50 dark:bg-warm-dark/15"
            role="alert"
          >
            <strong className="font-semibold">No hay conexión con el bot.</strong>{" "}
            {bot.error} Arranca el backend en el puerto 8787 y recarga.
          </div>
        )}

        <BotControls
          state={bot.state}
          offline={Boolean(bot.error)}
          loading={bot.controlling}
          error={bot.controlError}
          onStart={() => void bot.control("start")}
          onPause={() => void bot.control("pause")}
        />

        <div className="mt-4 space-y-3 sm:mt-6 sm:space-y-5">
          <PnlStrip state={bot.state} />
          <ArbMonitorPanel state={bot.state} />
          <SportsWatchlistPanel
            items={bot.state?.sports_watchlist ?? []}
            matches={bot.state?.last_cycle?.watchlist_matches ?? []}
            maxItems={Number(bot.state?.config?.sports_watchlist_max ?? 12)}
            onAdd={bot.addWatch}
            onRemove={bot.removeWatch}
          />
          <PositionsPanel positions={bot.positions} signals={bot.signals} />
          <ClosedTradesTable trades={bot.trades} />
          <div className="grid grid-cols-1 gap-3 sm:gap-5 lg:grid-cols-[minmax(0,0.85fr)_minmax(0,1.35fr)] lg:items-stretch lg:min-h-[24rem]">
            <PerformanceCalendar history={bot.pnlHistory} />
            <PnlChart
              history={bot.pnlHistory}
              curve={bot.pnlCurve}
              dayTimes={bot.pnlTimes}
              lastTs={bot.pnlLastTs}
              wins={bot.state?.wins ?? 0}
              losses={bot.state?.losses ?? 0}
            />
          </div>
        </div>

        <footer className="mt-6 flex min-w-0 flex-col gap-2 border-t-2 border-ink/12 pt-4 text-[0.95rem] uppercase tracking-[0.08em] text-muted sm:mt-8 sm:flex-row sm:flex-wrap sm:justify-between dark:border-white/10 dark:text-muted-inv">
          <span className="inline-flex min-w-0 items-start gap-1.5">
            <Eye size={12} strokeWidth={1.5} aria-hidden />
            Certainty desk · paper only
          </span>
          <span className="inline-flex min-w-0 items-start gap-1.5">
            <RefreshCw
              size={12}
              strokeWidth={1.5}
              className={bot.loading ? "motion-safe:animate-spin" : ""}
              aria-hidden
            />
            {bot.loading
              ? "Cargando…"
              : bot.liveSportsConnected
                ? "Goles en vivo · métricas 1 s"
                : "Auto · 1 s"}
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
              href="https://clob.polymarket.com/"
              target="_blank"
              rel="noreferrer"
            >
              CLOB
            </a>
          </span>
        </footer>
      </div>
    </>
  );
}
