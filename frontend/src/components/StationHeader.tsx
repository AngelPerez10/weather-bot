import { useEffect, useState } from "react";
import type { HealthResponse } from "@/lib/types";
import { Activity, Menu, Moon, Sun, WifiOff } from "lucide-react";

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
      <div className="flex min-h-14 flex-wrap items-center justify-between gap-x-6 gap-y-2 py-3">
        <div className="flex min-w-0 items-center gap-3">
          <Menu size={18} strokeWidth={1.75} className="icon-muted shrink-0 md:hidden" aria-hidden />
          <span className="font-display shrink-0 text-lg uppercase tracking-tight">Weather</span>
          <nav aria-label="Secciones" className="hidden min-w-0 items-center gap-5 md:flex">
            {NAV_LINKS.map((link) => (
              <a
                key={link.href}
                href={link.href}
                className="label-mono text-muted transition hover:text-ink dark:text-muted-inv dark:hover:text-ink-inv"
              >
                {link.label}
              </a>
            ))}
          </nav>
        </div>

        <div className="flex min-w-0 flex-wrap items-center gap-x-5 gap-y-1.5">
          <span className="label-mono flex items-center gap-1.5">
            <span
              className={live ? "live-dot" : "inline-block h-2 w-2 rounded-full bg-warm dark:bg-warm-dark"}
              aria-hidden
            />
            <StatusIcon size={13} strokeWidth={1.75} className="icon-muted" aria-hidden />
            {statusTitle}
          </span>
          <time
            className="label-mono tabular-nums"
            dateTime={new Date().toISOString()}
          >
            {now}
          </time>
          <button
            type="button"
            onClick={onToggleTheme}
            className="label-mono inline-flex cursor-pointer items-center gap-1.5 border-0 bg-transparent p-0 text-muted transition hover:text-ink active:scale-95 dark:text-muted-inv dark:hover:text-ink-inv"
            aria-label={theme === "dark" ? "Cambiar a modo día" : "Cambiar a modo noche"}
          >
            <span key={theme} className="inline-flex motion-safe:animate-icon-pop">
              {theme === "dark" ? (
                <Moon size={14} strokeWidth={1.75} aria-hidden />
              ) : (
                <Sun size={14} strokeWidth={1.75} aria-hidden />
              )}
            </span>
            {theme === "dark" ? "Noche" : "Día"}
          </button>
        </div>
      </div>
    </header>
  );
}
