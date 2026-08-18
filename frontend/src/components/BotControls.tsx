import type { HealthResponse } from "@/lib/types";
import { LoaderCircle, Radio, RefreshCw, ShieldCheck } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";

function formatTimestamp(value: string | null | undefined) {
  if (!value) return "Sin sincronización registrada";
  return new Intl.DateTimeFormat("es-MX", {
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(new Date(value));
}

export function BotControls({
  health,
  offline,
  loading,
  updatedAt,
  onRefresh,
}: {
  health: HealthResponse | null;
  offline: boolean;
  loading: boolean;
  updatedAt: Date | null;
  onRefresh: () => void;
}) {
  const discovery = offline ? "offline" : (health?.discovery.status ?? "starting");
  const healthy = discovery === "ok";
  const phaseLabel = offline
    ? "Sin enlace"
    : healthy
      ? "Sincronizado"
      : discovery === "degraded"
        ? "Degradado"
        : "Iniciando";
  const phaseHint = offline
    ? "No hay conexión con la API del VPS."
    : health?.discovery.last_error
      ? `Último error: ${health.discovery.last_error}`
      : `Último ciclo: ${formatTimestamp(health?.discovery.last_success_at)}`;

  return (
    <section className="station-panel motion-safe:animate-rise mt-4 overflow-hidden" aria-label="Estado del servicio">
      <div className="flex flex-col gap-0 lg:flex-row lg:items-stretch">
        <div className="flex min-w-0 flex-1 items-start gap-3 border-b border-ink/8 px-4 py-4 sm:px-5 lg:border-b-0 lg:border-r dark:border-white/8">
          <IconBadge icon={Radio} className="mt-0.5" />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <p className="label-mono m-0">Servicio Weather Trader</p>
              <span
                className={`inline-flex items-center gap-1.5 text-sm font-semibold uppercase tracking-[0.14em] ${
                  healthy
                    ? "text-edge dark:text-edge-dark"
                    : "text-warm dark:text-warm-dark"
                }`}
              >
                <span
                  className={`inline-block h-1.5 w-1.5 rounded-full ${
                    healthy
                      ? "bg-edge motion-safe:animate-live dark:bg-edge-dark"
                      : "bg-warm dark:bg-warm-dark"
                  }`}
                  aria-hidden
                />
                {phaseLabel}
              </span>
            </div>
            <p className="font-tape m-0 mt-2 text-2xl sm:text-3xl">
              {health?.execution === "paper" ? "Paper / shadow" : "Solo lectura"}
            </p>
            <p className="plain m-0 mt-2">{phaseHint}</p>
          </div>
        </div>

        <div className="flex min-w-0 shrink-0 flex-col justify-center gap-2 px-4 py-4 sm:px-5 lg:w-[22rem]">
          <p className="label-mono m-0 hidden lg:block">Acción</p>
          <div className="grid grid-cols-1 gap-px overflow-hidden border-2 border-ink/15 bg-ink/15 min-[360px]:grid-cols-2 dark:border-white/15 dark:bg-white/10">
            <button
              type="button"
              onClick={onRefresh}
              disabled={loading}
              className="inline-flex min-h-12 cursor-pointer items-center justify-center gap-2 border-0 bg-frost/95 px-3 text-base font-semibold text-ink transition hover:bg-edge hover:text-white disabled:cursor-not-allowed disabled:opacity-35 sm:min-h-14 dark:bg-frost-dark dark:text-ink-inv dark:hover:bg-edge-dark dark:hover:text-frost-dark"
            >
              {loading ? (
                <LoaderCircle size={16} className="motion-safe:animate-spin" aria-hidden />
              ) : (
                <RefreshCw size={16} aria-hidden />
              )}
              Actualizar
            </button>
            <button
              type="button"
              disabled
              className="inline-flex min-h-12 items-center justify-center gap-2 border-0 bg-edge/15 px-3 text-base font-semibold text-edge opacity-70 sm:min-h-14 dark:bg-edge-dark/20 dark:text-edge-dark"
            >
              <ShieldCheck size={16} aria-hidden />
              Dinero real bloqueado
            </button>
          </div>
          <p className="m-0 text-sm leading-snug text-muted dark:text-muted-inv">
            Panel actualizado {updatedAt ? formatTimestamp(updatedAt.toISOString()) : "—"}.
          </p>
        </div>
      </div>
    </section>
  );
}
