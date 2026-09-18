import { useEffect, useState } from "react";
import type { HealthResponse } from "@/lib/types";
import { Activity, Moon, Sun, WifiOff } from "lucide-react";

function formatClock(date: Date) {
  return date.toLocaleTimeString("es-MX", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
  });
}

const NAV_LINKS = [
  { href: "#section-control", label: "Control" },
  { href: "#section-markets", label: "Mercados" },
  { href: "#section-history", label: "Historial" },
];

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
  const StatusIcon = offline ? WifiOff : Activity;

  return (
    <header className="relative z-10 min-w-0 border-b border-ink/12 dark:border-white/12">
      <div className="flex min-h-14 flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3">
        <div className="flex min-w-0 flex-1 items-center gap-3 sm:gap-4">
          <span className="font-display shrink-0 text-base uppercase tracking-tight sm:text-lg">
            Weather
          </span>
          <nav
            aria-label="Secciones"
            className="-mx-1 flex min-w-0 max-w-full items-center gap-1 overflow-x-auto px-1 sm:gap-2 md:gap-5"
          >
            {NAV_LINKS.map((link) => (
              <a
                key={link.href}
                href={link.href}
                className="label-mono inline-flex min-h-9 shrink-0 items-center px-2 text-muted transition hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost dark:text-muted-inv dark:hover:text-ink-inv dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark"
              >
                {link.label}
              </a>
            ))}
          </nav>
        </div>

        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 sm:gap-x-5">
          <span className="label-mono flex items-center gap-1.5">
            <span
              className={live ? "live-dot" : "inline-block h-2 w-2 rounded-full bg-warm dark:bg-warm-dark"}
              aria-hidden
            />
            <StatusIcon size={13} strokeWidth={1.75} className="icon-muted" aria-hidden />
            <span className="hidden min-[380px]:inline">{statusTitle}</span>
            <span className="min-[380px]:hidden">{offline ? "Off" : live ? "On" : "…"}</span>
          </span>
          <time
            className="label-mono hidden tabular-nums sm:inline"
            dateTime={new Date().toISOString()}
          >
            {now}
          </time>
          <button
            type="button"
            onClick={onToggleTheme}
            className="label-mono inline-flex min-h-11 min-w-11 cursor-pointer items-center justify-center gap-1.5 border-0 bg-transparent px-2 text-muted transition hover:text-ink active:scale-95 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cold focus-visible:ring-offset-2 focus-visible:ring-offset-frost dark:text-muted-inv dark:hover:text-ink-inv dark:focus-visible:ring-cold-dark dark:focus-visible:ring-offset-frost-dark"
            aria-label={theme === "dark" ? "Cambiar a modo día" : "Cambiar a modo noche"}
          >
            <span key={theme} className="inline-flex motion-safe:animate-icon-pop">
              {theme === "dark" ? (
                <Moon size={14} strokeWidth={1.75} aria-hidden />
              ) : (
                <Sun size={14} strokeWidth={1.75} aria-hidden />
              )}
            </span>
            <span className="hidden sm:inline">{theme === "dark" ? "Noche" : "Día"}</span>
          </button>
        </div>
      </div>
    </header>
  );
}
