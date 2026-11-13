import type { PaperSignal } from "./types";

const labels = new Map<string, string>([
  ["forecast_center_too_close_to_bin", "Pronóstico en el rango o a menos de 2°"],
  ["ensemble_bias_capped", "Sesgo del ensemble limitado"],
  ["ensemble_forecast_unavailable", "Sin pronóstico de ensemble"],
  ["ensemble_forecast_stale", "Pronóstico de ensemble viejo"],
  ["ensemble_probability_below_threshold", "Probabilidad del ensemble bajo el mínimo"],
  ["model_probability_below_threshold", "Probabilidad bajo el mínimo"],
  ["net_edge_below_threshold", "Margen neto bajo el mínimo"],
  ["non_positive_expected_value", "Valor esperado no positivo"],
  ["entry_has_no_net_round_trip_profit", "Sin ganancia tras comisiones"],
  ["monotonic_confirmation_required", "Falta confirmación física"],
  ["high_confidence_confirmation_required", "Falta confirmación de alta confianza"],
  ["intraday_probability_not_monotonic_confirmation", "Probabilidad intradía sin sello físico"],
  ["value_entry_requires_monotonic_confirmation", "Entrada de valor sin sello físico"],
  ["primary_source_confirmation_unavailable", "Sin confirmación de la fuente oficial"],
  ["primary_source_confirmation_stale", "Confirmación oficial vieja"],
  ["primary_secondary_temperature_disagreement", "Fuentes en desacuerdo"],
  ["spread_too_wide", "Spread demasiado ancho"],
  ["maker_bid_too_far_behind_best_bid", "Puja detrás de la mejor"],
  ["orderbook_unavailable", "Sin libro de órdenes"],
  ["entry_book_stale", "Libro viejo"],
  ["weather_data_stale", "Dato meteorológico viejo"],
  ["exact_bucket_extreme_window_not_open", "Aún no es hora para rango exacto"],
  ["ensemble_local_entry_window_not_open", "Aún no es hora local de entrada"],
  ["target_date_not_today", "No es el día del mercado"],
  ["market_closed", "Mercado cerrado"],
  ["station_quarantined_pending_calibration", "Estación en cuarentena"],
  ["market_stream_disconnected", "Flujo de mercado desconectado"],
  ["fast_exit_liquidity_insufficient", "Liquidez de salida insuficiente"],
  ["exit_liquidity_insufficient", "Liquidez de salida insuficiente"],
]);

export function reasonLabel(code: string): string {
  return labels.get(code) ?? code.replaceAll("_", " ");
}

export function topReasons(
  signals: PaperSignal[],
  limit: number,
): { code: string; label: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const signal of signals) {
    if (signal.allowed !== false) continue;
    for (const code of signal.reasons) {
      counts.set(code, (counts.get(code) ?? 0) + 1);
    }
  }
  return Array.from(counts, ([code, count]) => ({ code, label: reasonLabel(code), count }))
    .sort((a, b) => b.count - a.count || (a.code < b.code ? -1 : a.code > b.code ? 1 : 0))
    .slice(0, Math.max(0, limit));
}

export function botVerdict(signal: PaperSignal): "entra" | "observa" | "rechaza" {
  if (signal.allowed) return "entra";
  return Number(signal.net_edge) > 0 ? "observa" : "rechaza";
}

export function confidenceStep(probability: number | string): 1 | 2 | 3 | 4 | 5 {
  const value = Number(probability);
  // NaN fails every comparison, so test it first: a missing probability must
  // never render as the highest confidence.
  if (!Number.isFinite(value) || value < 0.80) return 1;
  if (value < 0.90) return 2;
  if (value < 0.95) return 3;
  if (value < 0.99) return 4;
  return 5;
}

export function signalForMarket(
  signals: PaperSignal[],
  marketId: string,
  outcome: "Yes" | "No" = "No",
): PaperSignal | undefined {
  return signals.find((signal) => signal.market_id === marketId && signal.outcome === outcome)
    ?? signals.find((signal) => signal.market_id === marketId);
}
