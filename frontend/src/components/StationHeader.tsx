import { useEffect, useState, type ReactNode } from "react";
import type { BotState } from "@/lib/types";
import {
  Activity,
  Crosshair,
  Moon,
  Pause,
  FlaskConical,
  Ban,
  Clock3,
  WifiOff,
  Sun,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";

function formatClock(d: Date) {
  return d.toLocaleTimeString("es-MX", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: true,
  });
}

function statusMeta(status: string, offline: boolean) {
  if (offline) {
    return { title: "Sin conexión", hint: "El servidor no responde", icon: WifiOff };
  }
  if (status === "running") {
    return { title: "Activo", hint: "El bot está trabajando", icon: Activity };
  }
  if (status === "paused") {
    return { title: "Pausado", hint: "No abre operaciones nuevas", icon: Pause };
  }
  return { title: "Detenido", hint: "El bot no está en marcha", icon: Ban };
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
        className="mt-0.5 shrink-0 text-cold dark:text-cold-dark"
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
  state,
  offline,
  theme,
  onToggleTheme,
}: {
  state: BotState | null;
  offline: boolean;
  theme: "light" | "dark";
  onToggleTheme: () => void;
}) {
  const [now, setNow] = useState(() => formatClock(new Date()));
  useEffect(() => {
    const id = window.setInterval(() => setNow(formatClock(new Date())), 1000);
    return () => window.clearInterval(id);
  }, []);

  const status = offline ? "offline" : (state?.status ?? "stopped");
  const live = status === "running" && !offline;
  const label = statusMeta(status, offline);
  const mode = state?.mode === "real" ? "Dinero real" : "Práctica";

  return (
    <header className="relative z-10 min-w-0 border-b border-ink/15 pb-5 motion-safe:animate-rise sm:pb-6 dark:border-white/12">
      <div className="flex min-w-0 flex-col gap-5 sm:gap-6 lg:flex-row lg:items-end lg:justify-between lg:gap-10">
        <div className="min-w-0">
          <p className="label-mono mb-2 flex min-w-0 flex-wrap items-center gap-2 text-cold dark:text-cold-dark">
            <Crosshair size={14} strokeWidth={1.5} className="shrink-0" aria-hidden />
            <span className="min-w-0">Mesa de fútbol en vivo · paper</span>
          </p>
          <h1 className="font-display text-[clamp(1.4rem,6vw,2.75rem)] text-edge dark:text-edge-dark">
            SNIPE
          </h1>
          <p className="plain mt-3 m-0 max-w-xl text-pretty">
            Vigila únicamente tus partidos, reacciona a goles confirmados y compra líneas ya garantizadas; aguanta hasta el
            redeem y mide el resultado en práctica.
          </p>
          {state?.sports_external?.enabled ? (
            <div className="mt-2 space-y-1">
              <p
                className="meta m-0"
                title={[
                  "Sportradar Push",
                  state.sports_external.deferred_until_start
                    ? "diferido hasta el inicio"
                    : state.sports_external.push_connected
                      ? "conectado"
                      : "sin conexión",
                  state.sports_external.score_fallback_enabled
                    ? `respaldo ${state.sports_external.score_fallback_http_status === 200 ? "activo" : "esperando"}`
                    : null,
                  state.sports_external.last_goal_home && state.sports_external.last_goal_away
                    ? `último ${state.sports_external.last_goal_home} ${state.sports_external.last_goal_score ?? ""} ${state.sports_external.last_goal_away}`
                    : null,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              >
                Marcadores ·{" "}
                <span
                  className={
                    state.sports_external.deferred_until_start
                      ? "text-muted dark:text-muted-inv"
                      : state.sports_external.push_connected ||
                          state.sports_external.score_fallback_http_status === 200
                        ? "text-edge dark:text-edge-dark"
                        : "text-warm dark:text-warm-dark"
                  }
                >
                  {state.sports_external.deferred_until_start
                    ? "en espera"
                    : state.sports_external.push_connected
                      ? "OK"
                      : state.sports_external.score_fallback_http_status === 200
                        ? "respaldo OK"
                        : "sin feed"}
                </span>
              </p>
            </div>
          ) : null}
        </div>

        <div
          className="grid w-full min-w-0 grid-cols-2 gap-x-2 gap-y-3 border-t border-ink/10 pt-4 sm:flex sm:w-auto sm:flex-wrap sm:items-start sm:gap-0 sm:divide-x sm:divide-ink/15 sm:border-t-0 sm:pt-0 dark:border-white/10 dark:sm:divide-white/15"
          role="group"
          aria-label="Estado del desk"
        >
          <MetaItem icon={FlaskConical} label="Modo">
            <p className="m-0 text-base font-semibold">{mode}</p>
          </MetaItem>

          <MetaItem icon={label.icon} label="Estado">
            <p className="m-0 flex items-center gap-2 text-base font-semibold">
              <span
                className={`inline-block h-2 w-2 rounded-full ${
                  live
                    ? "bg-edge motion-safe:animate-live dark:bg-edge-dark"
                    : offline
                      ? "bg-warm dark:bg-warm-dark"
                      : "bg-muted"
                }`}
                aria-hidden
              />
              {label.title}
            </p>
            <p className="m-0 mt-0.5 text-base leading-snug text-muted dark:text-muted-inv">
              {label.hint}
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
                  className="mt-0.5 shrink-0 text-cold dark:text-cold-dark"
                  aria-hidden
                />
              ) : (
                <Sun
                  size={16}
                  strokeWidth={1.5}
                  className="mt-0.5 shrink-0 text-cold dark:text-cold-dark"
                  aria-hidden
                />
              )}
              <div>
                <p className="label-mono m-0">Pit</p>
                <p className="m-0 mt-1 text-base font-semibold underline-offset-4 group-hover:underline">
                  {theme === "dark" ? "Oscuro" : "Claro"}
                </p>
              </div>
            </button>
          </div>
        </div>
      </div>
    </header>
  );
}
