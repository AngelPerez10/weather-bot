import { useId, type ReactNode } from "react";
import type { HealthResponse, PaperAccount, PaperPosition } from "@/lib/types";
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
  health,
}: {
  account: PaperAccount | null;
  positions?: PaperPosition[];
  health: HealthResponse | null;
}) {
  const guillocheId = useId();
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
      ? "text-win"
      : account && net < 0
        ? "text-loss"
        : "";

  const today = new Date();
  const series = [today.getFullYear(), String(today.getMonth() + 1).padStart(2, "0"), String(today.getDate()).padStart(2, "0")].join("·");
  const folio = String(closed + openPositions).padStart(6, "0");

  const cells: {
    label: string;
    hint: string;
    value: ReactNode;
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
    },
    {
      label: "En juego",
      hint: account
        ? `Límite dinámico ${formatUsd(Number(account.deploy_limit))}`
        : "Dinero en posiciones abiertas",
      value: account ? formatUsd((deployed + reserved) * k) : "—",
    },
    {
      label: "Ganado / perdido",
      hint: account
        ? `Cerrado ${signedUsd(realized)} · abierto ${signedUsd(unrealized)}`
        : "Resultado neto de toda la cartera",
      value: account ? signedUsd(net * k) : "—",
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
          <span className="text-win">{wins}</span>
          <span className="text-[22px] text-t6">/</span>
          <span className="text-loss">{losses}</span>
        </span>
      ) : (
        "—"
      ),
    },
  ];

  return (
    <section
      className="boleto-slip-head relative min-w-0 overflow-hidden rounded-xl bg-panel text-t8"
      aria-label="Resumen de dinero"
    >
      <style>{`
        .boleto-slip-head { margin-top: -120px; box-shadow: 0 1px 2px rgb(18 40 32 / .08), 0 12px 32px -12px rgb(18 40 32 / .25); }
        .boleto-money-row { position: relative; display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)) 300px; }
        .boleto-money-cell { min-width: 0; padding: 22px 24px; border-right: 1px solid var(--color-t2); }
        .boleto-money-value { font-size: 34px; }
        .boleto-folio { min-width: 0; display: flex; flex-direction: column; justify-content: space-between; gap: 20px; padding: 22px 24px; }
        .boleto-stamp { align-self: flex-start; rotate: -4deg; border: 2px solid var(--color-serial); border-radius: 6px; padding: 6px 10px; color: var(--color-serial); font-family: var(--font-display); font-size: 18px; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; line-height: 1.05; }
        .boleto-stamp small { display: block; margin-top: 3px; font-size: 12px; font-weight: 700; letter-spacing: .12em; }
        @media (width < 1180px) {
          .boleto-money-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
          .boleto-money-cell { border-bottom: 1px solid var(--color-t2); }
          .boleto-money-cell:nth-child(even) { border-right: 0; }
          .boleto-folio { grid-column: 1 / -1; flex-direction: row; align-items: center; flex-wrap: wrap; }
        }
        @media (width < 720px) {
          .boleto-slip-head { margin-top: -96px; }
          .boleto-money-cell, .boleto-folio { padding: 16px; }
          .boleto-money-value { font-size: 26px; }
        }
      `}</style>
      <svg className="pointer-events-none absolute inset-0 h-full w-full opacity-55" viewBox="0 0 1200 160" preserveAspectRatio="none" aria-hidden>
        <defs>
          <pattern id={guillocheId} width="120" height="160" patternUnits="userSpaceOnUse">
            <path d="M0 80 C30 20 90 140 120 80" fill="none" stroke="var(--color-t2)" strokeWidth="1" />
            <path d="M0 70 C30 10 90 130 120 70" fill="none" stroke="var(--color-t2)" strokeWidth="1" />
            <path d="M0 90 C30 150 90 30 120 90" fill="none" stroke="var(--color-rose)" strokeWidth="1" />
            <path d="M0 100 C30 160 90 40 120 100" fill="none" stroke="var(--color-rose)" strokeWidth="1" />
          </pattern>
        </defs>
        <rect width="1200" height="160" fill={`url(#${guillocheId})`} />
      </svg>
      <div className="boleto-money-row">
        {cells.map((c) => (
          <div key={c.label} className="boleto-money-cell">
            <h3 className="m-0 mb-2.5 font-display text-[15px] font-bold uppercase tracking-[.08em] text-t6">{c.label}</h3>
            <p className={`boleto-money-value m-0 break-words font-mono font-medium leading-none tracking-[-.02em] tabular-nums ${c.tone ?? ""}`}>
              {c.value}
            </p>
            <p className="m-0 mt-2.5 text-[13px] text-t6">{c.hint}</p>
            {c.label === "Cierres" && account && (
              <p className="m-0 mt-1 flex flex-wrap gap-x-3 text-[13px] text-t6">
                <span>ganadas <span className="font-mono tabular-nums text-win">{wins}</span></span>
                <span>perdidas <span className="font-mono tabular-nums text-loss">{losses}</span></span>
              </p>
            )}
          </div>
        ))}
        <div className="boleto-folio">
          <span className="boleto-stamp">
            {health?.execution === "paper" ? (
              <>Muestra sin valor<small>Paper / shadow · dinero real bloqueado</small></>
            ) : (
              <>Solo lectura<small>Dinero real bloqueado</small></>
            )}
          </span>
          <span className="font-mono text-[13px] tabular-nums text-serial">Serie {series} — Nº {folio}</span>
        </div>
      </div>
    </section>
  );
}
