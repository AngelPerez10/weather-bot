import { useEffect, useState } from "react";
import { useActiveSection } from "@/hooks/useActiveSection";
import type { HealthResponse } from "@/lib/types";
import { LoaderCircle, Moon, RefreshCw, Sun, WifiOff } from "lucide-react";

function formatClock(date: Date) {
  return date.toLocaleTimeString("es-MX", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
  });
}

function formatTimestamp(value: string | null | undefined) {
  if (!value) return "Sin sincronización registrada";
  return new Intl.DateTimeFormat("es-MX", {
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(new Date(value));
}

const NAV_LINKS = [
  { href: "#section-control", label: "Control" },
  { href: "#section-markets", label: "Mercados" },
  { href: "#section-diagnostics", label: "Análisis" },
  { href: "#section-history", label: "Historial" },
];

export function StationHeader({
  health,
  offline,
  theme,
  onToggleTheme,
  loading,
  updatedAt,
  onRefresh,
}: {
  health: HealthResponse | null;
  offline: boolean;
  theme: "light" | "dark";
  onToggleTheme: () => void;
  loading: boolean;
  updatedAt: Date | null;
  onRefresh: () => void;
}) {
  const [now, setNow] = useState(() => new Date());
  const activeSection = useActiveSection();
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 1_000);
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
  const phaseLabel = offline ? "Sin enlace" : live ? "Sincronizado" : statusTitle;
  const phaseHint = offline
    ? "No hay conexión con la API del bot."
    : health?.discovery.last_error
      ? `Último error: ${health.discovery.last_error}`
      : `Último ciclo: ${formatTimestamp(health?.discovery.last_success_at)}`;
  const cycle = health?.discovery.paper_last_cycle_at;
  const cycleTime = cycle
    ? new Date(cycle).toLocaleTimeString("es-MX", { hour12: false })
    : "—";
  const updatedLabel = `Panel actualizado ${updatedAt ? formatTimestamp(updatedAt.toISOString()) : "—"}.`;
  const mode = health?.execution === "paper" ? "Paper / shadow" : "Solo lectura";

  return (
    <>
      <header className="boleto-top" aria-label="Servicio Weather Trader">
        <div className="boleto-top-in">
          <span className="shrink-0 font-display text-[24px] font-extrabold uppercase tracking-[.02em] max-[360px]:text-[20px]">
            Weather<b className="text-serial">·</b>Bot
          </span>
          <nav className="boleto-tabs" aria-label="Secciones">
            {NAV_LINKS.map((link) => (
              <a key={link.href} href={link.href} aria-current={activeSection === link.href ? "page" : undefined} className="boleto-nav-link">{link.label}</a>
            ))}
          </nav>
          <span
            className="ml-auto inline-flex min-w-0 items-center gap-2 text-sm"
            title={`Servicio Weather Trader · ${phaseLabel}. ${phaseHint} ${updatedLabel}`}
          >
            <span className={`h-2 w-2 shrink-0 rounded-full ${live ? "bg-win motion-safe:animate-live" : "bg-serial"}`} aria-hidden />
            {offline && <WifiOff size={14} className="hidden min-[1180px]:inline" aria-hidden />}
            <strong className="leading-tight">{statusTitle}</strong>
            <span className="boleto-cycle whitespace-nowrap text-t6">
              · Último ciclo <span className="font-mono tabular-nums">{cycleTime}</span>
            </span>
            <span className="sr-only">{phaseLabel}. {phaseHint} {updatedLabel}</span>
          </span>
          <time className="boleto-clock whitespace-nowrap font-mono text-sm tabular-nums text-t6" dateTime={now.toISOString()}>
            {formatClock(now)}
          </time>
          <button
            type="button"
            onClick={onToggleTheme}
            className="boleto-button"
            aria-label={theme === "dark" ? "Cambiar a modo día" : "Cambiar a modo noche"}
            title="Cambiar día / noche"
          >
            {theme === "dark" ? <Moon size={16} strokeWidth={1.75} aria-hidden /> : <Sun size={16} strokeWidth={1.75} aria-hidden />}
            <span className="boleto-button-label">{theme === "dark" ? "Noche" : "Día"}</span>
          </button>
          <button
            type="button"
            onClick={onRefresh}
            disabled={loading}
            className="boleto-button boleto-button-primary"
            aria-label="Actualizar"
            aria-busy={loading}
            title={updatedLabel}
          >
            {loading ? <LoaderCircle size={16} className="motion-safe:animate-spin" aria-hidden /> : <RefreshCw size={16} aria-hidden />}
            <span className="boleto-button-label">Actualizar</span>
          </button>
        </div>
        {!live && <div className="boleto-phase-hint" role="status">{phaseHint}</div>}
        <div className="boleto-mobile-mode"><span>{mode}</span><span>· Dinero real bloqueado</span></div>
      </header>
      <nav className="boleto-bottom-nav" aria-label="Secciones móviles">
        {NAV_LINKS.map((link) => (
          <a key={link.href} href={link.href} aria-current={activeSection === link.href ? "page" : undefined} className="boleto-nav-link">{link.label}</a>
        ))}
      </nav>
    </>
  );
}
