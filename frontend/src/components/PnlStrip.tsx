import type { ReactNode } from "react";
import type { BotState } from "@/lib/types";
import {
  Landmark,
  Scale,
  TrendingDown,
  TrendingUp,
  Wallet,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";

export function PnlStrip({ state }: { state: BotState | null }) {
  const pnlTone =
    state && state.net_pnl > 0
      ? "text-edge dark:text-edge-dark"
      : state && state.net_pnl < 0
        ? "text-warm dark:text-warm-dark"
        : "";

  const PnlIcon: LucideIcon =
    state && state.net_pnl < 0 ? TrendingDown : TrendingUp;

  const wins = state?.wins ?? 0;
  const losses = state?.losses ?? 0;
  const closed = wins + losses;

  const cells: {
    label: string;
    hint: string;
    value: ReactNode;
    icon: LucideIcon;
    tone?: string;
  }[] = [
    {
      label: "Banca",
      hint: state
        ? `Dinero total del ejercicio $${state.equity.toFixed(2)}`
        : "Dinero total del ejercicio",
      value: state ? `$${state.bank_usd.toFixed(0)}` : "—",
      icon: Landmark,
    },
    {
      label: "En juego",
      hint: state
        ? `Límite dinámico $${state.effective_deploy_limit_usd.toFixed(2)}`
        : "Dinero en posiciones abiertas",
      value: state
        ? `$${(state.deployed_usd + state.reserved_usd).toFixed(2)}`
        : "—",
      icon: Wallet,
    },
    {
      label: "Ganado / perdido",
      hint: state
        ? `Cerrado ${state.realized_pnl >= 0 ? "+" : ""}$${state.realized_pnl.toFixed(2)} · abierto ${state.unrealized_pnl >= 0 ? "+" : ""}$${state.unrealized_pnl.toFixed(2)}`
        : "Resultado neto de toda la cartera",
      value: state
        ? `${state.net_pnl >= 0 ? "+" : ""}$${state.net_pnl.toFixed(2)}`
        : "—",
      icon: PnlIcon,
      tone: pnlTone,
    },
    {
      label: "Cierres",
      hint:
        closed > 0 && state
          ? `${(state.win_rate * 100).toFixed(0)}% positivos · no incluye ${state.open_positions} abiertas`
          : "Operaciones completas ganadas / perdidas",
      value: state ? (
        <span className="inline-flex items-baseline gap-2">
          <span className="text-edge dark:text-edge-dark">{wins}</span>
          <span className="text-lg text-muted dark:text-muted-inv">/</span>
          <span className="text-warm dark:text-warm-dark">{losses}</span>
        </span>
      ) : (
        "—"
      ),
      icon: Scale,
    },
  ];

  return (
    <section
      className="station-panel grid grid-cols-1 motion-safe:animate-rise min-[390px]:grid-cols-2 md:grid-cols-4"
      style={{ animationDelay: "60ms" }}
      aria-label="Resumen de dinero"
    >
      {cells.map((c, i) => (
        <div
          key={c.label}
          className={`min-w-0 px-4 py-4 sm:px-5 sm:py-5 ${
            i % 2 === 0 ? "min-[390px]:border-r min-[390px]:border-ink/8 min-[390px]:dark:border-white/8" : ""
          } ${i < 3 ? "border-b border-ink/8 min-[390px]:border-b-0 dark:border-white/8" : ""} ${
            i < 2 ? "min-[390px]:border-b min-[390px]:border-ink/8 min-[390px]:dark:border-white/8 md:border-b-0" : ""
          } ${
            i < 3 ? "md:border-r md:border-ink/8 md:dark:border-white/8" : ""
          }`}
        >
          <div className="mb-3 flex items-center gap-2">
            <IconBadge icon={c.icon} />
            <p className="label-mono m-0">{c.label}</p>
          </div>
          <p
            className={`m-0 break-words font-tape text-[1.5rem] tabular-nums min-[390px]:text-2xl sm:text-3xl md:text-4xl ${c.tone ?? ""}`}
          >
            {c.value}
          </p>
          {c.label === "Cierres" && state ? (
            <p className="plain mt-2 m-0 flex flex-wrap gap-x-3 gap-y-0.5 text-sm">
              <span>
                <span className="text-edge dark:text-edge-dark">●</span> ganadas{" "}
                {wins}
              </span>
              <span>
                <span className="text-warm dark:text-warm-dark">●</span> perdidas{" "}
                {losses}
              </span>
            </p>
          ) : (
            <p className="plain mt-2 m-0 text-sm">{c.hint}</p>
          )}
        </div>
      ))}
    </section>
  );
}
