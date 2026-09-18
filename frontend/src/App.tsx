import { BotControls } from "@/components/BotControls";
import { ClosedTradesTable } from "@/components/ClosedTradesTable";
import { PerformanceCalendar } from "@/components/PerformanceCalendar";
import { PnlChart } from "@/components/PnlChart";
import { PnlStrip } from "@/components/PnlStrip";
import { PositionsPanel } from "@/components/PositionsPanel";
import { SectionHeading } from "@/components/SectionHeading";
import { SkyBackdrop } from "@/components/SkyBackdrop";
import { StationHeader } from "@/components/StationHeader";
import { WeatherMarketsPanel } from "@/components/WeatherMarketsPanel";
import { useBotState } from "@/hooks/useBotState";
import { useTheme } from "@/hooks/useTheme";
import { buildPnlFromTrades } from "@/lib/pnlHistory";
import { CloudSun, History, RefreshCw, Signal, SlidersHorizontal } from "lucide-react";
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
            className="motion-safe:animate-rise mt-4 rounded-xl border border-warm/30 bg-warm/10 px-4 py-3 text-sm backdrop-blur-sm dark:border-warm-dark/35 dark:bg-warm-dark/12"
            role="alert"
          >
            <strong className="font-semibold">No hay conexión con Weather Trader.</strong>{" "}
            {bot.error} Abre el túnel local al puerto 8080 y recarga.
          </div>
        )}

        {/* 1 — Control del bot: estado del servicio y el dinero que gobierna. */}
        <section className="mt-6 scroll-mt-4 sm:mt-8" aria-labelledby="section-control">
          <SectionHeading
            id="section-control"
            icon={SlidersHorizontal}
            step="01"
            title="Control del bot"
          />
          <div className="space-y-3 sm:space-y-5">
            <BotControls
              health={bot.health}
              offline={Boolean(bot.error)}
              loading={bot.refreshing}
              updatedAt={bot.updatedAt}
              onRefresh={() => void bot.refresh()}
            />
            <PnlStrip account={bot.account} positions={bot.positions} />
          </div>
        </section>

        {/* 2 — Mercados en vivo: lo que el desk vigila junto a lo que ya sostiene. */}
        <section className="mt-8 scroll-mt-4 sm:mt-10" aria-labelledby="section-markets">
          <SectionHeading id="section-markets" icon={Signal} step="02" title="Mercados en vivo" />
          <div className="grid grid-cols-1 gap-3 sm:gap-5 lg:grid-cols-2 lg:items-stretch xl:grid-cols-[minmax(0,1.35fr)_minmax(0,1fr)] 2xl:gap-6">
            <WeatherMarketsPanel
              markets={bot.markets}
              signals={bot.signals}
              targetDate={bot.targetDate}
            />
            <PositionsPanel
              positions={bot.positions}
              account={bot.account}
              signals={bot.signals}
              timezoneByMarketId={timezoneByMarketId}
            />
          </div>
        </section>

        {/* 3 — Historial: cierres, calendario y curva de banca. */}
        <section className="mt-8 scroll-mt-4 sm:mt-10" aria-labelledby="section-history">
          <SectionHeading id="section-history" icon={History} step="03" title="Historial" />
          <div className="space-y-3 sm:space-y-5">
            <ClosedTradesTable trades={bot.trades} />
            <div className="grid grid-cols-1 gap-3 sm:gap-5 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.3fr)] lg:items-stretch lg:min-h-[22rem] xl:min-h-[28rem] 2xl:min-h-[32rem] 2xl:gap-6">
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
        </section>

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
