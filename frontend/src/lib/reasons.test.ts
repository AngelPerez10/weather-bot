import { describe, expect, it } from "vitest";
import type { PaperSignal } from "./types";
import { botVerdict, confidenceStep, reasonLabel, signalForMarket, topReasons } from "./reasons";

function sig(partial: Partial<PaperSignal> = {}): PaperSignal {
  return {
    signal_id: "signal-1", market_id: "1", token_id: "token-1",
    title: "Temperatura máxima", city: "Madrid", target_date: "2026-11-13",
    outcome: "No", generated_at: "2026-11-13T12:00:00Z",
    model_probability: "0.99", ask_price: "0.90", net_edge: "0",
    expected_value: "0", observed_extreme: "20", observed_unit: "C",
    station_id: "LEMD", allowed: false, reasons: [],
    first_mover_observation: false, rapid_exit_tier: "not_ready",
    ...partial,
  };
}

describe("reasonLabel", () => {
  it.each([
    ["ensemble_forecast_unavailable", "Sin pronóstico de ensemble"],
    ["net_edge_below_threshold", "Margen neto bajo el mínimo"],
    ["monotonic_confirmation_required", "Falta confirmación física"],
    ["entry_has_no_net_round_trip_profit", "Sin ganancia tras comisiones"],
    ["spread_too_wide", "Spread demasiado ancho"],
    ["weather_data_stale", "Dato meteorológico viejo"],
    ["some_new_code", "some new code"],
  ])("traduce %s", (code, label) => {
    expect(reasonLabel(code)).toBe(label);
  });
});

describe("confidenceStep", () => {
  it.each([
    [0.5, 1], [0.799, 1], [0.80, 2], [0.899, 2], [0.90, 3],
    ["0.94", 3], [0.95, 4], [0.989, 4], [0.99, 5], [0.999, 5],
  ])("clasifica %s en el nivel %s", (probability, step) => {
    expect(confidenceStep(probability)).toBe(step);
  });

  it("un valor ausente o no numérico nunca se muestra como confianza máxima", () => {
    expect(confidenceStep(Number.NaN)).toBe(1);
    expect(confidenceStep("")).toBe(1);
    expect(confidenceStep("n/a")).toBe(1);
  });
});

describe("botVerdict", () => {
  it("prioriza allowed sobre el margen", () => {
    expect(botVerdict(sig({ allowed: true, net_edge: "-0.0035" }))).toBe("entra");
  });
  it("observa un margen positivo sin permiso de entrada", () => {
    expect(botVerdict(sig({ allowed: false, net_edge: "0.052" }))).toBe("observa");
  });
  it.each(["-0.0035", "0", 0])("rechaza un margen no positivo: %s", (net_edge) => {
    expect(botVerdict(sig({ allowed: false, net_edge }))).toBe("rechaza");
  });
});

describe("topReasons", () => {
  it("cuenta únicamente las señales no permitidas", () => {
    expect(topReasons([
      sig({ allowed: false, reasons: ["a", "b"] }),
      sig({ allowed: false, reasons: ["a"] }),
      sig({ allowed: true, reasons: ["a"] }),
    ], 5)).toEqual([
      { code: "a", label: "a", count: 2 },
      { code: "b", label: "b", count: 1 },
    ]);
  });
  it("desempata por código, traduce y limita los resultados", () => {
    expect(topReasons([sig({ reasons: ["weather_data_stale", "spread_too_wide"] })], 1))
      .toEqual([{ code: "spread_too_wide", label: "Spread demasiado ancho", count: 1 }]);
  });
  it("devuelve una lista vacía sin motivos o con límite cero", () => {
    expect(topReasons([], 5)).toEqual([]);
    expect(topReasons([sig({ reasons: ["a"] })], 0)).toEqual([]);
  });
});

describe("signalForMarket", () => {
  const yes = sig({ outcome: "Yes" });
  const no = sig({ outcome: "No" });
  const other = sig({ market_id: "2", outcome: "No" });
  it("prefiere No por defecto y filtra por mercado", () => {
    expect(signalForMarket([other, yes, no], "1")).toBe(no);
  });
  it("prefiere el resultado solicitado", () => {
    expect(signalForMarket([no, yes], "1", "Yes")).toBe(yes);
    expect(signalForMarket([yes, no], "1", "No")).toBe(no);
  });
  it("usa la señal disponible si falta el resultado preferido", () => {
    expect(signalForMarket([yes], "1")).toBe(yes);
    expect(signalForMarket([no], "1", "Yes")).toBe(no);
  });
  it("devuelve undefined si el mercado no tiene señal", () => {
    expect(signalForMarket([], "1")).toBeUndefined();
    expect(signalForMarket([other], "1")).toBeUndefined();
  });
});
