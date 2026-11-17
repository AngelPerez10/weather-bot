import { describe, expect, it } from "vitest";
import type { PaperSignal } from "./types";
import { confidenceStep, signalForMarket } from "./reasons";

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
