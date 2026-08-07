import type { BotState } from "@/lib/types";
import { LoaderCircle, Pause, Play, Radio } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";

export function BotControls({
  state,
  offline,
  loading,
  error,
  onStart,
  onPause,
}: {
  state: BotState | null;
  offline: boolean;
  loading: boolean;
  error: string | null;
  onStart: () => void;
  onPause: () => void;
}) {
  const running = state?.status === "running";
  const unavailable = offline || state == null || loading;

  const phase = offline ? "offline" : running ? "running" : "paused";
  const phaseLabel =
    phase === "offline" ? "Sin enlace" : phase === "running" ? "En marcha" : "En pausa";
  const phaseHint =
    phase === "offline"
      ? "No hay conexión con el bot."
      : phase === "running"
        ? "Escucha goles de tus partidos y prepara entradas paper garantizadas por el marcador."
        : "No abre locks nuevos.";

  return (
    <section
      className="station-panel motion-safe:animate-rise mt-4 overflow-hidden"
      aria-label="Controles del bot"
    >
      <div className="flex flex-col gap-0 lg:flex-row lg:items-stretch">
        {/* Status readout — instrument face */}
        <div className="flex min-w-0 flex-1 items-start gap-3 border-b border-ink/8 px-4 py-4 sm:px-5 lg:border-b-0 lg:border-r dark:border-white/8">
          <IconBadge icon={Radio} className="mt-0.5" />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <p className="label-mono m-0">Mando del desk · paper</p>
              <span
                className={`inline-flex items-center gap-1.5 text-sm font-semibold uppercase tracking-[0.14em] ${
                  phase === "running"
                    ? "text-edge dark:text-edge-dark"
                    : phase === "offline"
                      ? "text-warm dark:text-warm-dark"
                      : "text-muted dark:text-muted-inv"
                }`}
              >
                <span
                  className={`inline-block h-1.5 w-1.5 rounded-full ${
                    phase === "running"
                      ? "bg-edge motion-safe:animate-live dark:bg-edge-dark"
                      : phase === "offline"
                        ? "bg-warm dark:bg-warm-dark"
                        : "bg-muted"
                  }`}
                  aria-hidden
                />
                {phaseLabel}
              </span>
            </div>
            <p className="font-tape m-0 mt-2 text-2xl sm:text-3xl">
              {phase === "running" ? "Activo" : phase === "offline" ? "Offline" : "Pausado"}
            </p>
            <p className="plain m-0 mt-2">{phaseHint}</p>
            {error ? (
              <p className="m-0 mt-2 text-base text-warm dark:text-warm-dark" role="alert">
                {error}
              </p>
            ) : null}
          </div>
        </div>

        {/* Twin switch rail */}
        <div
          className="flex min-w-0 shrink-0 flex-col justify-center gap-2 px-4 py-4 sm:px-5 lg:w-[22rem]"
          role="group"
          aria-label="Iniciar o pausar"
        >
          <p className="label-mono m-0 hidden lg:block">Acción</p>
          <div className="grid grid-cols-1 gap-px overflow-hidden border-2 border-ink/15 bg-ink/15 min-[360px]:grid-cols-2 dark:border-white/15 dark:bg-white/10">
            <button
              type="button"
              onClick={onStart}
              disabled={unavailable || running}
              aria-pressed={running}
              className={`inline-flex min-h-12 cursor-pointer items-center justify-center gap-2 border-0 px-3 text-base font-semibold transition disabled:cursor-not-allowed disabled:opacity-35 sm:min-h-14 ${
                running
                  ? "bg-edge/15 text-edge dark:bg-edge-dark/20 dark:text-edge-dark"
                  : "bg-frost/95 text-ink hover:bg-edge hover:text-white dark:bg-frost-dark dark:text-ink-inv dark:hover:bg-edge-dark dark:hover:text-frost-dark"
              }`}
            >
              {loading && !running ? (
                <LoaderCircle size={16} className="motion-safe:animate-spin" aria-hidden />
              ) : (
                <Play size={15} fill="currentColor" aria-hidden />
              )}
              Iniciar
            </button>
            <button
              type="button"
              onClick={onPause}
              disabled={unavailable || !running}
              aria-pressed={!running && !offline}
              className={`inline-flex min-h-12 cursor-pointer items-center justify-center gap-2 border-0 px-3 text-base font-semibold transition disabled:cursor-not-allowed disabled:opacity-35 sm:min-h-14 ${
                !running && !offline && state
                  ? "bg-warm/12 text-warm dark:bg-warm-dark/15 dark:text-warm-dark"
                  : "bg-frost/95 text-ink hover:bg-warm/90 hover:text-white dark:bg-frost-dark dark:text-ink-inv dark:hover:bg-warm-dark dark:hover:text-frost-dark"
              }`}
            >
              {loading && running ? (
                <LoaderCircle size={16} className="motion-safe:animate-spin" aria-hidden />
              ) : (
                <Pause size={15} fill="currentColor" aria-hidden />
              )}
              Pausar
            </button>
          </div>
          <p className="m-0 text-sm leading-snug text-muted dark:text-muted-inv">
            {running
              ? "Pulsa Pausar para detener entradas nuevas."
              : "Pulsa Iniciar para reanudar el ciclo."}
          </p>
        </div>
      </div>
    </section>
  );
}
