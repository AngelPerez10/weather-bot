import { Target } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import type { DistributionSnapshot } from "@/lib/types";

function usd(n: number, signed = false): string {
  const sign = signed ? (n > 0 ? "+" : n < 0 ? "−" : "") : "";
  return `${sign}$${Math.abs(n).toFixed(2)}`;
}

function pct(n: number): string {
  return `${Math.round(n * 100)}%`;
}

/** The strategy panel (2026-09-15): every open bin the distribution lane
 * holds, with the model's probability then and now, what it paid and what the
 * position would fetch, plus the lane's own scoreboard. Polls /v1/distribution
 * on its own so the legacy paper endpoints (now idle) never gate it. */
export function DistributionPanel({
  snap,
  error,
}: {
  snap: DistributionSnapshot | null;
  error: string | null;
}) {
  const positions = [...(snap?.positions ?? [])].sort((a, b) => (a.opened_at < b.opened_at ? 1 : -1));
  const trades = [...(snap?.trades ?? [])].filter((t) => t.pnl != null).reverse().slice(0, 12);
  const realized = Number(snap?.realized_pnl ?? 0);
  const openCost = snap?.dist_open_cost ?? 0;
  const cash = Number(snap?.cash ?? 0);
  const budget = Number(snap?.budget ?? 0);

  return (
    <section
      className="station-panel desk-panel-h flex w-full min-w-0 flex-col overflow-hidden motion-safe:animate-rise"
      style={{ animationDelay: "240ms" }}
      aria-label="Carril de distribución"
    >
      <div className="shrink-0 border-b border-ink/8 px-4 py-3 sm:px-5 dark:border-white/8">
        <div className="flex items-start gap-3">
          <IconBadge icon={Target} className="mt-0.5" />
          <div className="min-w-0">
            <p className="label-mono m-0 mb-1">Estrategia · distribución</p>
            <h2 className="section-title">Bins probables comprados barato</h2>
            <p className="plain mt-2 m-0">
              Compra los 2–3 resultados más probables de cada ciudad un día antes, vende cuando el
              mercado converge, corta los que mueren.
            </p>
          </div>
        </div>
        {snap ? (
          <div className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1 text-sm tabular-nums sm:grid-cols-4">
            <div>
              <p className="label-mono m-0">Realizado</p>
              <p className={`m-0 font-tape text-base ${realized > 0 ? "text-edge dark:text-edge-dark" : realized < 0 ? "text-warm dark:text-warm-dark" : ""}`}>
                {usd(realized, true)}
              </p>
            </div>
            <div>
              <p className="label-mono m-0">Cierres</p>
              <p className="m-0 font-tape text-base">
                {snap.dist_closed} <span className="text-xs text-muted dark:text-muted-inv">(✓ {snap.dist_wins} · ✗ {snap.dist_losses})</span>
              </p>
            </div>
            <div>
              <p className="label-mono m-0">En juego</p>
              <p className="m-0 font-tape text-base">
                {usd(openCost)} <span className="text-xs text-muted dark:text-muted-inv">de {usd(budget)}</span>
              </p>
            </div>
            <div>
              <p className="label-mono m-0">Caja libre</p>
              <p className="m-0 font-tape text-base">{usd(cash)}</p>
            </div>
          </div>
        ) : null}
        {snap && snap.dist_avg_win != null && snap.dist_avg_loss != null ? (
          <p className="plain m-0 mt-1 text-xs">
            Gana {usd(snap.dist_avg_win, true)} / pierde {usd(snap.dist_avg_loss, true)} de media ·
            saltadas: caro {snap.dist_skipped_price}, poco retorno {snap.dist_skipped_return}, demasiado bueno{" "}
            {snap.dist_skipped_too_good ?? 0}, profundidad {snap.dist_skipped_depth}
          </p>
        ) : null}
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        <div className="sticky top-0 z-10 flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1 border-b border-ink/6 bg-frost/90 px-4 py-2.5 backdrop-blur-sm sm:px-5 dark:border-white/6 dark:bg-frost-dark/90">
          <p className="label-mono m-0">Abiertas ahora</p>
          <p className="m-0 text-sm tabular-nums text-muted dark:text-muted-inv">
            {positions.length} · {snap?.dist_events_entered ?? 0} eventos tomados
          </p>
        </div>

        {error ? (
          <p className="m-0 px-4 py-6 text-center plain text-sm sm:px-5">Sin datos del carril: {error}</p>
        ) : positions.length === 0 ? (
          <p className="m-0 px-4 py-8 text-center plain text-sm sm:px-5">
            Sin posiciones. El carril compra cuando un bin probable está barato (retorno esperado
            +30 % a +250 %).
          </p>
        ) : (
          <ul className="m-0 list-none divide-y divide-ink/8 p-0 dark:divide-white/8">
            {positions.map((p, i) => {
              const shares = Number(p.shares);
              const cost = Number(p.cost);
              const avg = Number(p.avg_price);
              const pEntry = Number(p.probability_at_entry);
              const pNow = Number(p.last_probability);
              const fair = shares * pNow - cost;
              const dying = pNow <= 0.1;
              return (
                <li
                  key={p.token_id}
                  className="station-row bg-frost/80 px-4 py-3 motion-safe:animate-rise sm:px-5 dark:bg-frost-dark/80"
                  style={{ animationDelay: `${200 + i * 35}ms` }}
                >
                  <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
                    <div className="flex min-w-0 items-center gap-2">
                      <span className="inline-flex shrink-0 items-center rounded bg-ink/8 px-1.5 py-0.5 text-xs font-semibold tracking-wide dark:bg-white/10">
                        {p.local_date.slice(5)}
                      </span>
                      <span className="truncate text-sm font-semibold">{p.city}</span>
                    </div>
                    <p
                      className={`m-0 shrink-0 font-tape text-base tabular-nums ${
                        fair > 0 ? "text-edge dark:text-edge-dark" : fair < 0 ? "text-warm dark:text-warm-dark" : "text-muted dark:text-muted-inv"
                      }`}
                      title="Valor esperado hoy (acciones × probabilidad del modelo) menos lo pagado"
                    >
                      {usd(fair, true)}
                    </p>
                  </div>
                  <p className="m-0 mt-1 truncate text-sm text-muted dark:text-muted-inv" title={p.title}>
                    {p.title.replace(/^Will the /, "").replace(/\?$/, "")}
                  </p>
                  <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-muted dark:text-muted-inv">
                    <span>
                      Pagó <strong className="font-tape text-ink dark:text-ink-inv">{usd(cost)}</strong> a {avg.toFixed(3)}
                    </span>
                    <span title="Probabilidad del modelo cuando entró → ahora">
                      Prob. <strong className="font-tape text-ink dark:text-ink-inv">{pct(pEntry)}</strong> → {" "}
                      <strong className={`font-tape ${dying ? "text-warm dark:text-warm-dark" : "text-ink dark:text-ink-inv"}`}>{pct(pNow)}</strong>
                    </span>
                    <span title="Retorno esperado al entrar">
                      Esperado <strong className="font-tape text-edge dark:text-edge-dark">+{Math.round((pEntry / avg - 1) * 100)}%</strong>
                    </span>
                    {dying ? <span className="text-warm dark:text-warm-dark">bin muriendo → se corta si hay comprador</span> : null}
                  </div>
                </li>
              );
            })}
          </ul>
        )}

        {trades.length ? (
          <>
            <div className="sticky top-0 z-10 flex items-baseline justify-between border-y border-ink/6 bg-frost/90 px-4 py-2.5 backdrop-blur-sm sm:px-5 dark:border-white/6 dark:bg-frost-dark/90">
              <p className="label-mono m-0">Últimos cierres</p>
            </div>
            <ul className="m-0 list-none divide-y divide-ink/8 p-0 dark:divide-white/8">
              {trades.map((t) => {
                const pnl = Number(t.pnl);
                return (
                  <li key={`${t.token_id}-${t.at}`} className="flex flex-wrap items-center justify-between gap-x-3 px-4 py-2 text-sm sm:px-5">
                    <span className="min-w-0 truncate text-muted dark:text-muted-inv" title={t.title}>
                      {t.city} · {t.title.replace(/^Will the (highest|lowest) temperature in [^ ]+( [^ ]+)? be /, "").replace(/ on .*$/, "")} · {t.reason.replace(/_/g, " ")}
                    </span>
                    <span className={`font-tape tabular-nums ${pnl > 0 ? "text-edge dark:text-edge-dark" : pnl < 0 ? "text-warm dark:text-warm-dark" : ""}`}>
                      {usd(pnl, true)}
                    </span>
                  </li>
                );
              })}
            </ul>
          </>
        ) : null}
      </div>
    </section>
  );
}
