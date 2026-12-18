import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { PaperDiagnostics } from "@/lib/diagnostics";
import { AviationWarning, DiagnosticsView } from "./DiagnosticsPanel";

const now = "2026-12-18T16:30:00Z";
const data: PaperDiagnostics = {
  as_of: now,
  risk: {
    enabled: true, daily_limit: "15", realized_today: "-2.5", open_cost: "3",
    reserved_buys: "4", remaining: "5.5", per_order_limit: "5", minimum_notional: "5",
  },
  discovery: {
    recent_interval: 15, last_scan: now, scans: 4, notices: 1, early_additions: 2,
    verified: 6, unverified: 1, recovered: 2, official_followups: 3, errors: [],
    active_verified: 4, active_urls: 4, waiting_for_date: 1,
  },
  performance: {
    closes: 2, net: "-1", fees: "0.07", max_drawdown: "2", profit_factor: "0.5",
    average_win: "1", average_loss: "2",
    cities: [{
      city: "Madrid", closes: 2, wins: 1, losses: 1, net: "-1",
      cost: "10", fees: "0.07", return_percent: "-10",
    }],
    losses: [{
      trade_id: "t1", city: "Madrid", station: "LEMD", side: "No",
      closed_at: now, entry: "0.9", exit: "0", fees: "0.03", net: "-2",
      reason: "market_resolution_loss", category: "settlement", average_wins_to_recover: 2,
    }],
  },
  races: {
    reports: 1, historical: 0, fresh: 1, delayed: 0, visible_without_purchase: 1,
    reasons: { visible_depth: 1 },
    recent: [{
      market_id: "m1", question: "Will the highest temperature in Madrid be 16°C on December 18?",
      side: "No", station_id: "LEMD", best_ask: "0.985", "ask_shares_le_0.985": "6",
      observed_at: now, received_at: now, at: now, liquidity: "visible_depth", purchased: false,
    }],
  },
  study: {
    ready: true, notional: "10", latency_ms: 250, main_wait_seconds: 20, error: null,
    delays: [0, 2, 5, 20].map((seconds) => ({
      seconds, samples: 1, quoted: 1, filled: 1, pending: 1, wins: 0, losses: 0,
      net: null, missed: {},
    })),
  },
};

function view(name: Parameters<typeof DiagnosticsView>[0]["view"], offline = false) {
  return renderToStaticMarkup(
    <DiagnosticsView data={data} view={name} offline={offline} onViewChange={() => {}} />,
  );
}

describe("vistas de diagnóstico", () => {
  it("distingue la pausa de AWC de la saturación del presupuesto local", () => {
    const blocked = renderToStaticMarkup(<AviationWarning blocked={3600} retry={3600} />);
    expect(blocked).toContain("HTTP 429");
    expect(blocked).toContain("60 min");
    const local = renderToStaticMarkup(<AviationWarning retry={22} />);
    expect(local).toContain("cuota local");
    expect(local).toContain("22 s");
    expect(local).not.toContain("429");
    expect(renderToStaticMarkup(<AviationWarning blocked={0} retry={0} />)).toBe("");
  });

  it("explica el margen al descartar una orden y el máximo por compra", () => {
    const example: PaperDiagnostics = {
      ...data,
      discovery: { ...data.discovery, errors: ["awc_rate_limited"], awc_blocked_seconds: 100 },
      entry_blocks: [{
        market_id: "m1", city: "Madrid", title: data.races.recent[0].question, outcome: "No",
        generated_at: now, budget: "7.00", minimum: "10", reason: "daily_risk_below_minimum",
      }],
    };
    const html = renderToStaticMarkup(
      <DiagnosticsView data={example} view="Oportunidades" offline={false} onViewChange={() => {}} />,
    );
    expect(html).toContain("Hasta $5.00 por compra");
    expect(html).toContain("$7.00");
    expect(html).toContain("$10.00");
    expect(html).toContain("El margen diario no cubre el mínimo");
    expect(html).toContain("HTTP 429");
    expect(html).not.toContain("awc_rate_limited");
  });

  it("separa el riesgo disponible, la liquidez observada y las compras", () => {
    const html = view("Oportunidades");
    expect(html).toContain("$5.50");
    expect(html).toContain("4 / 4");
    expect(html).toContain("admita la fecha solicitada");
    expect(html).toContain("98.5¢");
    expect(html).toContain("sin compra registrada");
    expect(html).not.toContain("Con compra");
  });

  it("muestra las cuatro esperas sin atribuir beneficio a los casos pendientes", () => {
    const html = view("Esperas");
    expect(html.match(/<tbody>.*?<\/tbody>/)?.[0].match(/<td><strong[^>]*>—<\/strong><\/td>/g)).toHaveLength(4);
    expect(html).toContain("250 ms");
  });

  it("conserva costes y retornos negativos por ciudad", () => {
    const html = view("Ciudades");
    expect(html).toContain("Madrid");
    expect(html).toContain("-10.00%");
    expect(html).toContain("-$1.00");
  });

  it("avisa cuando la última lectura es antigua y conserva los motivos de pérdida", () => {
    const html = view("Pérdidas", true);
    expect(html).toContain("Se conserva la última lectura");
    expect(html).toContain("Resultado adverso");
    expect(html).toContain("-$2.00");
    expect(html).toContain("Por cada dólar perdido");
  });
});
