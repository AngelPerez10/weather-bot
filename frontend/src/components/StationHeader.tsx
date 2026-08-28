import { useEffect, useState, type ReactNode } from "react";
import type { HealthResponse } from "@/lib/types";
import {
  Activity,
  Clock3,
  CloudSun,
  FlaskConical,
  Moon,
  Sun,
  WifiOff,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";

function formatClock(date: Date) {
  return date.toLocaleTimeString("es-MX", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
  });
}

function MetaItem({
  icon: Icon,
  label,
  children,
}: {
  icon: LucideIcon;
  label: string;
  children: ReactNode;
}) {
  return (
    <div className="flex min-w-0 items-start gap-2.5 px-0 py-1 sm:px-4 first:sm:pl-0 last:sm:pr-0">
      <Icon
        size={16}
        strokeWidth={1.5}
        className="icon-accent mt-0.5 shrink-0"
        aria-hidden
      />
      <div className="min-w-0">
        <p className="label-mono m-0">{label}</p>
        <div className="mt-1">{children}</div>
      </div>
    </div>
  );
}

export function StationHeader({
  health,
  offline,
  theme,
  onToggleTheme,
}: {
  health: HealthResponse | null;
  offline: boolean;
  theme: "light" | "dark";
  onToggleTheme: () => void;
}) {
  const [now, setNow] = useState(() => formatClock(new Date()));
  useEffect(() => {
    const timer = window.setInterval(() => setNow(formatClock(new Date())), 1_000);
    return () => window.clearInterval(timer);
  }, []);

  const discovery = health?.discovery.status ?? "not_started";
  const live = !offline && discovery === "ok";
  const statusTitle = offline
    ? "Sin conexión"
    : discovery === "ok"
      ? "Activo"
      : discovery === "degraded"
        ? "Degradado"
        : "Iniciando";
  const statusHint = live
    ? "El bot está trabajando"
    : offline
      ? "El servidor no responde"
      : "Preparando el catálogo climático";
  const StatusIcon = offline ? WifiOff : Activity;

  return (
    <header className="relative z-10 min-w-0 border-b border-ink/15 pb-5 motion-safe:animate-rise sm:pb-6 dark:border-white/12">
      <div className="flex min-w-0 flex-col gap-5 sm:gap-6 lg:flex-row lg:items-end lg:justify-between lg:gap-10">
        <div className="min-w-0">
          <p className="label-mono mb-2 flex min-w-0 flex-wrap items-center gap-2 icon-accent">
            <CloudSun size={14} strokeWidth={1.5} className="shrink-0" aria-hidden />
            <span className="min-w-0">Mercados de temperatura · paper/shadow</span>
          </p>
          <h1
            className="font-display text-[clamp(1.4rem,6vw,2.75rem)] text-edge dark:text-edge-dark"
            style={{ textShadow: "4px 4px 0 rgba(0,0,0,0.28)" }}
          >
            WEATHER
          </h1>
          <p className="plain mt-3 m-0 max-w-xl text-pretty">
            Simulación auditable con clima y libro reales, órdenes maker, banca y P&amp;L.
            Sin firma ni envío de órdenes reales.
          </p>
        </div>

        <div
          className="grid w-full min-w-0 grid-cols-2 gap-x-2 gap-y-3 border-t border-ink/10 pt-4 sm:flex sm:w-auto sm:flex-wrap sm:items-start sm:gap-0 sm:divide-x sm:divide-ink/15 sm:border-t-0 sm:pt-0 dark:border-white/10 dark:sm:divide-white/15"
          role="group"
          aria-label="Estado del desk"
        >
          <MetaItem icon={FlaskConical} label="Modo">
            <p className="m-0 text-base font-semibold">Paper / shadow</p>
          </MetaItem>

          <MetaItem icon={StatusIcon} label="Estado">
            <p className="m-0 flex items-center gap-2 text-base font-semibold">
              <span
                className={`inline-block h-2 w-2 rounded-full ${
                  live
                    ? "bg-edge motion-safe:animate-live dark:bg-edge-dark"
                    : "bg-warm dark:bg-warm-dark"
                }`}
                aria-hidden
              />
              {statusTitle}
            </p>
            <p className="m-0 mt-0.5 text-base leading-snug text-muted dark:text-muted-inv">
              {statusHint}
            </p>
          </MetaItem>

          <MetaItem icon={Clock3} label="Hora">
            <time
              className="m-0 block text-base font-semibold tabular-nums"
              dateTime={new Date().toISOString()}
            >
              {now}
            </time>
          </MetaItem>

          <div className="min-w-0 py-1 sm:py-0 sm:pl-4">
            <button
              type="button"
              onClick={onToggleTheme}
              className="group flex w-full cursor-pointer items-start gap-2.5 rounded-lg border-0 bg-transparent p-0 text-left transition motion-safe:hover:opacity-80"
              aria-label={theme === "dark" ? "Cambiar a modo día" : "Cambiar a modo noche"}
            >
              {theme === "dark" ? (
                <Moon
                  size={16}
                  strokeWidth={1.5}
                  className="icon-accent mt-0.5 shrink-0"
                  aria-hidden
                />
              ) : (
                <Sun
                  size={16}
                  strokeWidth={1.5}
                  className="icon-accent mt-0.5 shrink-0"
                  aria-hidden
                />
              )}
              <div>
                <p className="label-mono m-0">Cielo</p>
                <p className="m-0 mt-1 text-base font-semibold underline-offset-4 group-hover:underline">
                  {theme === "dark" ? "Noche" : "Día"}
                </p>
              </div>
            </button>
          </div>
        </div>
      </div>
    </header>
  );
}
