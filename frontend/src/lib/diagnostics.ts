export type Amount = string;

export interface CityResult {
  city: string;
  closes: number;
  wins: number;
  losses: number;
  net: Amount;
  cost: Amount;
  fees: Amount;
  return_percent: Amount | null;
}

export interface LossReview {
  trade_id: string;
  city: string;
  station: string;
  side: "Yes" | "No";
  closed_at: string;
  entry: Amount;
  exit: Amount;
  fees: Amount;
  net: Amount;
  reason: string;
  category: string;
  average_wins_to_recover: number | null;
}

export interface DelayResult {
  seconds: number;
  samples: number;
  quoted: number;
  filled: number;
  pending: number;
  wins: number;
  losses: number;
  net: Amount | null;
  missed: Record<string, number>;
}

export interface RaceSample {
  market_id: string;
  question: string;
  station_id: string;
  side: "Yes" | "No";
  best_ask: Amount | null;
  "ask_shares_le_0.985"?: Amount;
  observed_at: string;
  received_at: string;
  at: string;
  liquidity: string;
  purchased: boolean;
}

export interface PaperDiagnostics {
  as_of: string;
  risk: {
    enabled: boolean;
    daily_limit: Amount;
    per_order_limit?: Amount | null;
    minimum_notional?: Amount;
    realized_today: Amount;
    open_cost: Amount;
    reserved_buys: Amount;
    remaining: Amount;
  };
  entry_blocks?: {
    generated_at: string;
    market_id: string;
    title: string;
    city: string;
    outcome: "Yes" | "No";
    reason: string;
    budget: Amount | null;
    minimum: Amount | null;
  }[];
  discovery: {
    recent_interval: number;
    last_scan: string | null;
    scans: number;
    notices: number;
    early_additions: number;
    verified: number;
    unverified: number;
    active_urls: number;
    active_verified: number;
    waiting_for_date: number;
    recovered: number;
    official_followups: number;
    awc_blocked_seconds?: number;
    awc_retry_seconds?: number;
    awc_http_429_count?: number;
    book_minimum_lots?: Record<string, number>;
    errors: string[];
  };
  performance: {
    closes: number;
    net: Amount;
    fees: Amount;
    max_drawdown: Amount;
    profit_factor: Amount | null;
    average_win: Amount | null;
    average_loss: Amount | null;
    cities: CityResult[];
    losses: LossReview[];
  };
  races: {
    reports: number;
    historical: number;
    fresh: number;
    delayed: number;
    visible_without_purchase: number;
    reasons: Record<string, number>;
    recent: RaceSample[];
  };
  study: {
    ready: boolean;
    notional: Amount;
    latency_ms: number;
    main_wait_seconds: number;
    error: string | null;
    delays: DelayResult[];
  };
}

const usd = new Intl.NumberFormat("es-MX", {
  style: "currency", currency: "USD", currencyDisplay: "narrowSymbol",
});

export function dollars(value: Amount | null): string {
  if (value === null || !value.trim() || !Number.isFinite(Number(value))) return "—";
  const n = Number(value);
  if (n !== 0 && Math.abs(n) < 0.005) return n < 0 ? "−<$0.01" : "<$0.01";
  return usd.format(n);
}

export function cents(value: Amount | null): string {
  return value !== null && value.trim() && Number.isFinite(Number(value))
    ? Number((Number(value) * 100).toFixed(2)).toString() + "¢"
    : "—";
}

const reasons: Record<string, string> = {
  missing: "Libro ausente",
  stale: "Precio vencido",
  desynchronized: "Libro desincronizado",
  no_ask: "Sin oferta de venta",
  ask_above_0985: "Por encima de 98.5¢",
  visible_depth: "Volumen visible",
  below_lot: "Volumen insuficiente",
  no_executable_depth: "Se agotó la oferta",
  price_outside_limit: "Precio fuera de rango",
  missing_book_or_evidence: "Falta precio o confirmación",
  primary_source_unverified: "Fuente pendiente",
  stale_book: "Precio vencido",
  late_sample: "Muestra tardía",
  execution_unconfirmed: "Precio sin reconfirmar",
  contractual_seal_required: "Lectura sin confirmar",
  contract_changed: "Cambió el contrato",
  blocked_by_policy: "Filtros de entrada",
  evaluation_error: "Error al evaluar la muestra",
  no_immediate_order: "Sin compra inmediata",
  restart: "Reinicio del bot",
  daily_risk_committed: "Riesgo diario comprometido",
  daily_risk_below_minimum: "El margen diario no cubre el mínimo",
  order_risk_below_minimum: "El lote supera el límite por compra",
  entry_budget_below_minimum: "Presupuesto inferior al mínimo",
  entry_depth_below_minimum: "Volumen insuficiente al precio permitido",
  forecast_entry_cooldown: "Intervalo entre pronósticos",
  entry_limit_unavailable: "Sin precio límite válido",
  fast_exit_liquidity_required: "Sin liquidez de salida inmediata",
  entry_limit_below_floor: "Precio por debajo del mínimo permitido",
  entry_limit_crosses_ask: "La puja alcanzaría la oferta",
  market_already_entered: "Ya hay una orden, una posición o una entrada de hoy",
  open_market_limit: "Límite de mercados simultáneos",
  daily_entry_limit: "Límite diario de compras",
  value_open_market_limit: "Límite de entradas de valor simultáneas",
  daily_value_entry_limit: "Límite diario de entradas de valor",
  anomaly_open_market_limit: "Límite de anomalías simultáneas",
  awc_rate_limited: "Límite de consultas a AWC",
  settlement: "Resultado adverso",
  forecast_exit: "Pronóstico invalidado",
  stop: "Salida de protección",
  fees: "Coste de comisiones",
  other: "Otro cierre",
  gamma: "Consulta de mercados",
  sources: "Verificación",
  weather: "Lectura oficial",
  books: "Libros",
  race_log: "Registro de precios",
};

export function describeReason(key: string): string {
  return reasons[key] ?? key.replaceAll("_", " ");
}
