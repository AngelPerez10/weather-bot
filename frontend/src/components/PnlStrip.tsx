import type { ReactNode } from "react";
import type { PaperAccount, PaperPosition } from "@/lib/types";
import {
  Landmark,
  Scale,
  TrendingDown,
  TrendingUp,
  Wallet,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import { useCountUp } from "@/hooks/useCountUp";

function formatUsd(n: number, decimals = 2): string {
  return `$${n.toFixed(decimals)}`;
}

function signedUsd(n: number): string {
  const sign = n >= 0 ? "+" : "";
  return `${sign}$${n.toFixed(2)}`;
}

/** Open P&L at the market's real opinion (bid/ask midpoint) rather than the
 * backend's forced-sale mark (best bid), which on thin books swings to a lone
 * bargain bid at 0.50 while sellers still ask 0.96 -- see PositionsPanel. */
function fairUnrealized(positions: PaperPosition[] | undefined, fallback: number): number {
  if (!positions || positions.length === 0) return fallback;
  return positions.reduce((total, position) => {
    const bid = position.best_bid == null ? null : Number(position.best_bid);
    const ask = position.best_ask == null ? null : Number(position.best_ask);
    const mark =
      bid != null && ask != null ? (bid + ask) / 2 : bid ?? ask ?? Number(position.mark_price);
    return total + Number(position.shares) * mark - Number(position.cost_basis);
  }, 0);
}

export function PnlStrip({
  account,
  positions,
}: {
  account: PaperAccount | null;
  positions?: PaperPosition[];
}) {
  const k = useCountUp();
  const equity = Number(account?.equity ?? 0);
  const bank = Number(account?.starting_bankroll ?? equity) + Number(account?.realized_pnl ?? 0);
  const deployed = Number(account?.deployed ?? 0);
  const reserved = Number(account?.reserved_for_orders ?? 0);
  const realized = Number(account?.realized_pnl ?? 0);
  const unrealized = fairUnrealized(positions, Number(account?.unrealized_pnl ?? 0));
  const net = realized + unrealized;
  const wins = account?.wins ?? 0;
  const losses = account?.losses ?? 0;
  const closed = wins + losses;
  const openPositions = account?.open_positions ?? 0;
  const winRate = closed > 0 ? wins / closed : 0;

  const pnlTone =
    account && net > 0
      ? "text-edge dark:text-edge-dark drop-shadow-[0_0_18px_rgba(31,138,90,0.35)] dark:drop-shadow-[0_0_18px_rgba(74,214,154,0.3)]"
      : account && net < 0
        ? "text-warm dark:text-warm-dark drop-shadow-[0_0_18px_rgba(214,106,46,0.3)] dark:drop-shadow-[0_0_18px_rgba(240,160,106,0.28)]"
        : "";

  const PnlIcon: LucideIcon = account && net < 0 ? TrendingDown : TrendingUp;

  const cells: {
    label: string;
    hint: string;
    value: ReactNode;
    icon: LucideIcon;
    tone?: string;
  }[] = [
    {
      label: "Banca",
      hint: account
        ? `Dinero total del ejercicio ${formatUsd(equity)}`
        : "Dinero total del ejercicio",
      value: account
        ? formatUsd((Number.isFinite(bank) ? bank : equity) * k, 0)
        : "—",
      icon: Landmark,
    },
    {
      label: "En juego",
      hint: account
        ? `Límite dinámico ${formatUsd(Number(account.deploy_limit))}`
        : "Dinero en posiciones abiertas",
      value: account ? formatUsd((deployed + reserved) * k) : "—",
      icon: Wallet,
    },
    {
      label: "Ganado / perdido",
      hint: account
        ? `Cerrado ${signedUsd(realized)} · abierto ${signedUsd(unrealized)}`
        : "Resultado neto de toda la cartera",
      value: account ? signedUsd(net * k) : "—",
      icon: PnlIcon,
      tone: pnlTone,
    },
    {
      label: "Cierres",
      hint:
        closed > 0 && account
          ? `${(winRate * 100).toFixed(0)}% positivos · no incluye ${openPositions} abiertas`
          : "Operaciones completas ganadas / perdidas",
      value: account ? (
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
          style={{ animationDelay: `${120 + i * 70}ms` }}
          className={`min-w-0 px-4 py-4 motion-safe:animate-rise sm:px-5 sm:py-5 ${
            i % 2 === 0
              ? "min-[390px]:border-r min-[390px]:border-ink/8 min-[390px]:dark:border-white/8"
              : ""
          } ${i < 3 ? "border-b border-ink/8 min-[390px]:border-b-0 dark:border-white/8" : ""} ${
            i < 2
              ? "min-[390px]:border-b min-[390px]:border-ink/8 min-[390px]:dark:border-white/8 md:border-b-0"
              : ""
          } ${i < 3 ? "md:border-r md:border-ink/8 md:dark:border-white/8" : ""}`}
        >
          <div className="mb-2 flex items-center gap-1.5">
            <IconBadge icon={c.icon} />
            <p className="label-mono m-0">{c.label}</p>
          </div>
          <p
            className={`m-0 break-words font-tape text-lg leading-none tabular-nums sm:text-xl ${c.tone ?? ""}`}
          >
            {c.value}
          </p>
          {c.label === "Cierres" && account ? (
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
