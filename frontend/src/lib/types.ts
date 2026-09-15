export type DiscoveryStatus = "ok" | "starting" | "degraded" | "not_started";

export interface DiscoveryHealth {
  status: DiscoveryStatus;
  last_success_at: string | null;
  last_error: string | null;
  paper_last_cycle_at?: string | null;
  paper_last_error?: string | null;
}

export interface HealthResponse {
  status: string;
  execution: "disabled" | "paper";
  discovery: DiscoveryHealth;
}

export interface MarketOutcome {
  label: string;
  token_id: string;
}

export interface DiscoveredMarket {
  market_id: string;
  condition_id: string;
  event_id: string;
  /** Polymarket /event/{slug} — not the same as market.slug for multi-outcome events. */
  event_slug?: string;
  slug: string;
  question: string;
  description: string;
  resolution_source: string | null;
  outcomes: MarketOutcome[];
  liquidity: string | number | null;
  volume: string | number | null;
  closes_at: string | null;
  restricted: boolean;
  accepting_orders: boolean;
  rule_hash: string;
  status: "NO_TRADE" | "RESEARCH_ONLY";
  no_trade_reasons: string[];
  resolution_spec: ResolutionSpec | null;
}

export interface ResolutionSpec {
  market_id: string;
  city: string | null;
  station_name: string | null;
  station_id: string | null;
  station_type: "ICAO" | "WMO" | "PWS" | "OTHER" | "UNKNOWN";
  resolution_source: string | null;
  timezone: string | null;
  local_date: string | null;
  unit: string | null;
  rounding_method: string;
  observation_window_start: string | null;
  observation_window_end: string | null;
  official_daily_report_required: boolean;
  confidence: string | number;
  ambiguities: string[];
  trade_allowed: boolean;
  original_rules: string;
  rules_hash: string;
}

/**
 * One evaluated candidate. This is where the desk's live weather reading and
 * executable quote live — /v1/markets carries only the contract and its rules.
 */
export interface PaperSignal {
  signal_id: string;
  market_id: string;
  token_id: string;
  title: string;
  city: string;
  target_date: string;
  outcome: "Yes" | "No";
  generated_at: string;
  model_probability: string | number;
  ask_price: string | number;
  net_edge: string | number;
  expected_value: string | number;
  observed_extreme: string | number;
  observed_unit: string;
  station_id: string;
  allowed: boolean;
  reasons: string[];
  first_mover_observation: boolean;
  rapid_exit_tier: "not_ready" | "bootstrap" | "confirmed" | "first_mover";
}

export interface ShadowProposal {
  proposal_id: string;
  market_id: string;
  token_id: string;
  generated_at: string;
  expires_at: string;
  limit_price: string;
  shares: string;
  expected_value: string;
  explanation: string[];
  status: "PROPOSED_NOT_SENT";
}

export interface ClosedTrade {
  market_id: string;
  title: string;
  outcome: string;
  entry_avg: number;
  pnl: number;
  closed_ts: number;
}

export interface PaperAccount {
  mode: "paper_shadow";
  updated_at: string;
  starting_bankroll: string | number;
  cash: string | number;
  equity: string | number;
  deploy_limit: string | number;
  reserve: string | number;
  unallocated_cash: string | number;
  deployed: string | number;
  reserved_for_orders: string | number;
  available_to_deploy: string | number;
  realized_pnl: string | number;
  unrealized_pnl: string | number;
  high_water_realized_profit: string | number;
  open_positions: number;
  open_orders: number;
  wins: number;
  losses: number;
  signals_today: number;
  fills_today: number;
  last_cycle_at: string | null;
  last_weather_at: string | null;
  last_error: string | null;
}

export interface PaperPosition {
  position_id: string;
  market_id: string;
  token_id: string;
  title: string;
  city: string;
  target_date: string;
  outcome: "Yes" | "No";
  opened_at: string;
  shares: string | number;
  average_entry: string | number;
  cost_basis: string | number;
  mark_price: string | number;
  unrealized_pnl: string | number;
  entry_fees?: string | number;
  realized_pnl: string | number;
  first_exit_completed: boolean;
  exit_order_submitted_at?: string | null;
  exit_order_price?: string | number;
  exit_queue_ahead_shares?: string | number;
  best_bid?: string | number | null;
  best_ask?: string | number | null;
  exit_bid_depth?: string | number;
  book_received_at?: string | null;
  exit_status?: string;
  station_id?: string;
}

export interface PaperClosedTrade {
  trade_id: string;
  market_id: string;
  title: string;
  city: string;
  target_date: string;
  outcome: "Yes" | "No";
  entry_average: string | number;
  exit_price: string | number;
  shares: string | number;
  pnl: string | number;
  closed_at: string;
  reason: string;
}

/** ISO date (YYYY-MM-DD) → realized PnL that day. */
export type DailyPnlHistory = Record<string, number>;

/** ISO date → unix seconds of the last close that day. */
export type DailyPnlTimestamps = Record<string, number>;

export interface PnlCurvePoint {
  ts: number;
  pnl: number;
  cumulative: number;
  day: string;
  outcome?: string;
  market_id?: string;
}

/** /v1/distribution — the distribution lane's ledger and scoreboard. */
export interface DistributionPosition {
  token_id: string;
  market_id: string;
  condition_id: string;
  title: string;
  city: string;
  station_id: string;
  local_date: string;
  kind: string;
  shares: string;
  cost: string;
  avg_price: string;
  probability_at_entry: string;
  opened_at: string;
  last_probability: string;
}

export interface DistributionTrade {
  token_id: string;
  title: string;
  city: string;
  side: string;
  shares: string;
  price: string;
  pnl: string | null;
  probability: string;
  at: string;
  reason: string;
  hold_hours: number;
}

export interface DistributionSnapshot {
  enabled: boolean;
  budget: string;
  cash: string;
  realized_pnl: string;
  positions: DistributionPosition[];
  trades: DistributionTrade[];
  dist_open_positions: number;
  dist_open_cost: number;
  dist_realized_pnl: number;
  dist_closed: number;
  dist_wins: number;
  dist_losses: number;
  dist_avg_win: number | null;
  dist_avg_loss: number | null;
  dist_events_entered: number;
  dist_skipped_price: number;
  dist_skipped_return: number;
  dist_skipped_depth: number;
  dist_skipped_budget: number;
  dist_skipped_too_good?: number;
  dist_last_cycle_at: string | null;
  dist_last_error: string | null;
}

