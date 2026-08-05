import type { ArbitrageMonitorStats, BotState } from "@/lib/types";
import { IconBadge } from "@/components/IconBadge";
import { Layers, ScanLine } from "lucide-react";

function pct(edge: number): string {
  return `${(edge * 100).toFixed(2)}%`;
}

export function ArbMonitorPanel({ state }: { state: BotState | null }) {
  const arb: ArbitrageMonitorStats | undefined = state?.arbitrage_monitor;
  const best = arb?.best_last_scan;
  const edgeTone =
    (arb?.best_edge_seen ?? 0) > 0
      ? "text-edge dark:text-edge-dark"
      : "text-muted dark:text-muted-inv";

  return (
    <section
      className="station-panel motion-safe:animate-rise relative overflow-hidden px-4 py-4 sm:px-5 sm:py-5"
      style={{ animationDelay: "90ms" }}
      aria-label="Monitor de underround sombra"
    >
      <div className="pointer-events-none absolute inset-0 opacity-[0.07] motion-safe:animate-scan bg-[linear-gradient(transparent_0%,rgba(255,255,255,0.35)_50%,transparent_100%)] dark:opacity-[0.05]" />
      <div className="relative flex flex-wrap items-start justify-between gap-3">
        <div className="flex items-center gap-2">
          <IconBadge icon={ScanLine} />
          <div>
            <p className="label-mono m-0">Underround sombra</p>
            <p className="plain m-0 mt-1 text-sm text-muted dark:text-muted-inv">
              Solo lectura · sin fills
            </p>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <span className="label-mono rounded border border-ink/15 px-2 py-1 text-xs dark:border-white/15">
            YES+NO
          </span>
          <span className="label-mono rounded border border-ink/15 px-2 py-1 text-xs dark:border-white/15">
            MULTI
          </span>
        </div>
      </div>

      <div className="relative mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        {[
          { label: "Hits YES+NO", value: arb?.parity_hits ?? 0 },
          { label: "Cerca YES+NO", value: arb?.parity_near_miss ?? 0 },
          { label: "Hits MULTI", value: arb?.neg_risk_hits ?? 0 },
          { label: "Cerca MULTI", value: arb?.neg_risk_near_miss ?? 0 },
        ].map((cell) => (
          <div
            key={cell.label}
            className="min-w-0 border border-ink/10 px-3 py-3 dark:border-white/10"
          >
            <p className="label-mono m-0 text-xs">{cell.label}</p>
            <p className="font-tape m-0 mt-1 text-2xl tabular-nums">
              {cell.value}
            </p>
          </div>
        ))}
      </div>

      <div className="relative mt-4 flex flex-wrap items-end justify-between gap-3 border-t border-ink/10 pt-3 dark:border-white/10">
        <div className="min-w-0">
          <p className="label-mono m-0 text-xs">Mejor borde visto</p>
          <p className={`font-tape m-0 mt-1 text-3xl tabular-nums ${edgeTone}`}>
            {arb ? pct(arb.best_edge_seen) : "—"}
          </p>
          <p className="plain m-0 mt-2 truncate text-sm">
            {best?.title ?? "Sin hit en el último barrido"}
          </p>
        </div>
        <div className="flex items-center gap-2 text-sm text-muted dark:text-muted-inv">
          <IconBadge icon={Layers} />
          <span>
            {arb?.scans ?? 0} barridos · {arb?.positive_event_scans ?? 0} con
            hit
          </span>
        </div>
      </div>
    </section>
  );
}
