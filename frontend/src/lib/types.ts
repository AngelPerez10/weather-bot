export type BotStatus = "running" | "paused" | "stopped";

export interface CyclePulse {
  considered: number;
  signals: number;
  trades: number;
  exits: number;
  skipped_reasons: Record<string, number>;
  maker_funnel?: Record<string, number>;
  candidate_diagnostics?: CandidateDiagnostic[];
  sports_candidates?: SportsCandidate[];
  watchlist_matches?: SportsWatchMatch[];
  watchlist_removed?: number;
  trigger?: "scheduled" | "sportradar_goal" | string;
  market_data?: {
    clob_ws_hits?: number;
    clob_rest_fallbacks?: number;
    clob_connected?: boolean;
    clob_subscribed_tokens?: number;
    clob_cached_tokens?: number;
  };
  timings_ms: Record<string, number>;
  ts: string;
}

export interface SportsCandidate {
  market_id: string;
  event_slug: string;
  title: string;
  outcome: string;
  ask: number;
  ask_size: number;
  size_usd: number;
  score?: string | null;
  period?: string | null;
  elapsed?: string | null;
  goal_scorer?: string | null;
  goal_team?: string | null;
  goal_recent?: boolean;
  source?: string | null;
  decision: string;
}

export interface SportsWatchMatch {
  watchlist_ids: string[];
  event_slug: string;
  title: string;
  home_team?: string | null;
  away_team?: string | null;
  home_logo?: string | null;
  away_logo?: string | null;
  score?: string | null;
  period?: string | null;
  elapsed?: string | null;
  live?: boolean;
  analyzing?: boolean;
  goal_market_count?: number;
  published_goal_market_count?: number;
  open_position_count?: number;
  entry_block_reason?: string | null;
  ended?: boolean;
  goal_scorer?: string | null;
  goal_team?: string | null;
  last_goal_at?: number | null;
  goal_recent?: boolean;
  ready?: boolean;
  source?: string | null;
  flashscore_match_id?: string | null;
  flashscore_url?: string | null;
  polymarket_url?: string | null;
  start_time?: string | null;
  seconds_to_start?: number | null;
  external_active?: boolean;
}

export interface LiveSportsPayload {
  watchlist_matches: SportsWatchMatch[];
  trigger?: string;
  timings_ms?: Record<string, number>;
  ts?: string | number | null;
}

export interface CandidateDiagnostic {
  market_id: string;
  title: string;
  outcome: "YES" | "NO" | string;
  ask: number;
  edge: number;
  probability: number;
  decision_kind: string;
  taker_entries: number;
  action: string;
  shadow?: boolean;
}

export interface BotState {
  strategy: string;
  execution_profile: string;
  mode: "paper" | "real";
  status: BotStatus;
  bank_usd: number;
  realized_pnl: number;
  unrealized_pnl: number;
  net_pnl: number;
  equity: number;
  cash_available: number;
  portfolio_value: number;
  equity_high_water: number;
  drawdown_usd: number;
  drawdown_pct: number;
  max_drawdown_pct: number;
  fees_paid: number;
  deployed_usd: number;
  reserved_usd: number;
  deploy_limit_base_usd: number;
  effective_deploy_limit_usd: number;
  open_positions: number;
  open_orders: number;
  settlements: number;
  execution_metrics: ExecutionMetrics;
  maker_order_metrics: MakerOrderMetrics;
  execution_attribution: Record<string, ExecutionAttribution>;
  decision_calibration: DecisionCalibration;
  opportunity_markouts: OpportunityMarkouts;
  maker_quote_markouts?: OpportunityMarkouts;
  fill_markouts?: FillMarkouts;
  research_recorder?: ResearchRecorderStats;
  arbitrage_monitor?: ArbitrageMonitorStats;
  reward_quote_metrics: RewardQuoteMetrics;
  rival_monitor: boolean;
  sports_external?: SportsExternalHealth;
  sports_watchlist?: SportsWatchItem[];
  win_rate: number;
  wins: number;
  losses: number;
  profile_metrics: ProfileMetrics;
  config: Record<string, number | boolean | string>;
  last_cycle: CyclePulse | null;
  updated_at: string;
}

export interface SportsExternalHealth {
  provider: string;
  enabled: boolean;
  active?: boolean;
  deferred_until_start?: boolean;
  push_connected?: boolean;
  push_http_status?: number | null;
  schedule_http_status?: number | null;
  snapshots?: number;
  manual_only?: boolean;
  watch_targets?: number;
  watched_events?: number;
  goal_events?: number;
  ignored_goal_events?: number;
  last_goal_scorer?: string | null;
  last_goal_at?: number | null;
  last_goal_home?: string | null;
  last_goal_away?: string | null;
  last_goal_score?: string | null;
  last_goal_period?: string | null;
  last_error?: string | null;
  score_fallback_enabled?: boolean;
  score_fallback_http_status?: number | null;
  score_fallback_last_poll?: number | null;
  score_fallback_snapshots?: number;
  score_fallback_goal_events?: number;
  score_fallback_error?: string | null;
  flashscore_enabled?: boolean;
  flashscore_http_status?: number | null;
  flashscore_last_poll?: number | null;
  flashscore_matched?: number;
  flashscore_goal_events?: number;
  flashscore_error?: string | null;
  push_goal_events?: number;
  schedule_goal_events?: number;
  polymarket_goal_events?: number;
  gamma_goal_events?: number;
  polymarket_ws_connected?: boolean;
  kickoff_shadow?: KickoffShadowHealth;
}

export interface KickoffShadowHealth {
  enabled: boolean;
  shadow_only: true;
  active?: boolean;
  deferred_until_start?: boolean;
  http_status?: number | null;
  poll_sec?: number;
  effective_poll_sec?: number;
  idle_poll_sec?: number;
  daily_budget?: number;
  requests_today?: number;
  remaining_budget?: number;
  budget_exhausted?: boolean;
  watch_targets?: number;
  matched_events?: number;
  last_poll_at?: number | null;
  last_latency_ms?: number | null;
  last_error?: string | null;
  goal_events?: number;
  races?: number;
  kickoff_wins?: number;
  primary_wins?: number;
  pending_races?: number;
  last_race_winner?: string | null;
  last_race_delta_ms?: number | null;
}

export interface SportsWatchItem {
  id: string;
  query: string;
  slug?: string | null;
  added_ts: number;
}

export interface ExecutionMetrics {
  attempts: number;
  fills: number;
  rejects: number;
  partials: number;
  fill_rate: number;
  avg_latency_ms: number;
  avg_abs_slippage: number;
  taker_attempts: number;
  taker_fills: number;
  taker_rejects: number;
  taker_partials: number;
  taker_fill_rate: number;
  maker_attempts: number;
  maker_fills: number;
  unattributed_attempts: number;
  reason_counts: Record<string, number>;
}

export interface MakerOrderMetrics {
  placed: number;
  cancelled: number;
  open: number;
  orders_with_fill: number;
  fill_events: number;
  order_fill_rate: number;
  cancel_rate: number;
  cancel_reason_counts?: Record<string, number>;
  placed_last_15m?: number;
  placed_last_1h?: number;
  cancelled_last_15m?: number;
  cancelled_last_1h?: number;
  short_lived_cancelled?: number;
  median_cancel_age_sec?: number;
  diagnosed_orders: number;
  diagnosed_order_hours: number;
  orders_with_observed_trades: number;
  orders_with_marketable_trades: number;
  observed_trade_events: number;
  marketable_trade_events: number;
  marketable_trade_shares: number;
  queue_consumed_shares: number;
  observed_trades_per_order_hour: number;
}

export interface MarkoutHorizon {
  horizon: "5m" | "30m" | "2h" | "6h" | "24h";
  seconds: number;
  samples: number;
  positive: number;
  positive_rate: number;
  avg_net_markout_per_share: number;
  median_net_markout_per_share: number;
  avg_return_on_cost: number;
  segment?: string;
  role?: string;
  outcome?: string;
}

export interface OpportunityMarkouts {
  probes: number;
  completed_horizons: number;
  pending_horizons: number;
  by_horizon: MarkoutHorizon[];
  by_segment: MarkoutHorizon[];
  by_outcome?: MarkoutHorizon[];
  passive_by_horizon?: MarkoutHorizon[];
  passive_by_segment?: MarkoutHorizon[];
  passive_by_outcome?: MarkoutHorizon[];
}

export interface FillMarkouts extends OpportunityMarkouts {
  by_role: MarkoutHorizon[];
}

export interface ResearchRecorderStats {
  enabled: boolean;
  backend?: "sqlite" | "postgresql" | "disabled";
  snapshots: number;
  candidates: number;
  compressed_bytes: number;
  disk_bytes: number;
  last_snapshot_ts: number;
  write_failures?: number;
  last_error?: string;
  interval_sec: number;
  retention_days: number;
}

export interface ArbOutcomeSnapshot {
  name: string;
  ask: number;
}

export interface ArbScanSnapshot {
  kind: "parity" | "neg_risk";
  title: string;
  slug?: string | null;
  sum: number;
  fees_est: number;
  edge: number;
  outcomes: ArbOutcomeSnapshot[];
}

export interface ArbitrageMonitorStats {
  enabled: boolean;
  scans: number;
  parity_hits: number;
  parity_near_miss: number;
  neg_risk_hits: number;
  neg_risk_near_miss: number;
  best_edge_seen: number;
  best_last_scan: ArbScanSnapshot | null;
  near_miss_last_scan: ArbScanSnapshot | null;
  last_scan_ts: number;
  exhaustive_events_last_scan: number;
  positive_events_last_scan: number;
  positive_event_scans: number;
  parity_hits_last_scan?: number;
  parity_near_miss_last_scan?: number;
  neg_risk_hits_last_scan?: number;
  neg_risk_near_miss_last_scan?: number;
  mlb_daily?: {
    enabled: boolean;
    events: number;
    binary_markets: number;
    candidate_legs: number;
    last_refresh_ts: number;
    last_error?: string | null;
  };
  paper_execution_enabled?: boolean;
  paper_packages?: number;
  paper_legs?: number;
  paper_notional_usd?: number;
  paper_fees_usd?: number;
  paper_skips?: Record<string, number>;
  last_execution?: {
    ts: number;
    kind: string;
    title: string;
    slug?: string | null;
    edge: number;
    notional_usd: number;
    fees_usd: number;
    legs: number;
  } | null;
}

export interface ExecutionAttribution {
  fills: number;
  buy_fills: number;
  sell_fills: number;
  shares: number;
  notional_usd: number;
  fees_usd: number;
  reward_eligible_fills: number;
}

export interface DecisionCalibration {
  attributed_buy_fills: number;
  missing_decision_buy_fills: number;
  settled_buy_fills: number;
  settled_shares: number;
  brier_score: number;
  raw_brier_score: number;
  log_loss: number;
  avg_predicted_probability: number;
  observed_win_rate: number;
  predicted_ev_usd: number;
  raw_predicted_ev_usd: number;
}

export interface ExecutionDecision {
  probability: number;
  raw_probability: number;
  edge: number;
  market_bid: number;
  market_ask: number;
  forecast_p50: number | null;
  forecast_p10?: number | null;
  forecast_p90?: number | null;
  forecast_local_anchor_c?: number | null;
  forecast_model_disagreement_c?: number | null;
  forecast_source: string | null;
  forecast_confidence: number | null;
  forecast_age_sec: number;
  observed_min_c: number | null;
  observed_max_c: number | null;
  observation_count: number;
  maker_recent_sell_events?: number;
  maker_recent_sell_notional_usd?: number;
  maker_flow_score_multiplier?: number;
  decision_kind: string;
  ts_ms: number;
}

export interface RewardQuoteMetrics {
  eligible_open_orders: number;
  eligible_markets: number;
  eligible_capital_usd: number;
  daily_pool_ceiling_usd: number;
  continuous_quote_seconds: number;
  reward_pnl_included_usd: number;
}

export interface ProfileMetrics {
  buy_fills: number;
  sell_fills: number;
  micro_buy_fills: number;
  micro_fill_ratio: number;
  avg_buy_usd: number;
  median_buy_usd: number;
  scaled_positions: number;
  max_entries_single_position: number;
  maker_fills: number;
  taker_fills: number;
  reward_eligible_maker_fills: number;
  maker_notional_usd: number;
  taker_notional_usd: number;
  maker_orders_placed: number;
  maker_orders_cancelled: number;
  yes_buy_fills: number;
  no_buy_fills: number;
  yes_deployed_share: number;
  rival_copy_buys: number;
  rival_copy_sells: number;
  rival_copy_skipped: number;
  rival_markets_followed: number;
  rival_market_own_buys: number;
}

export interface Position {
  market_id: string;
  title: string;
  category?: string;
  event_slug?: string | null;
  city: string;
  day: string;
  station_id?: string | null;
  station_name?: string | null;
  resolution_source?: string | null;
  token_id: string;
  outcome: string;
  shares: number;
  avg_price: number;
  mark: number;
  unrealized_pnl: number;
  usd_deployed: number;
  entries: number;
  exits: number;
  status: "open" | "closed";
  last_entry_ts?: number;
}

/** Completed inventory round-trip (matches backend wins/losses counts). */
export interface ClosedTrade {
  market_id: string;
  title: string;
  city: string;
  day: string;
  outcome: "YES" | "NO" | string;
  pnl: number;
  result: "win" | "loss" | "flat";
  shares: number;
  entry_avg: number;
  exit_price: number;
  exit_role: string;
  opened_ts: number;
  closed_ts: number;
}

export interface Signal {
  market_id: string;
  title: string;
  city: string;
  day: string;
  metric: string;
  outcome: string;
  p50: number | null;
  edge: number;
  ask: number;
  p_yes: number;
  probability: number;
  score: number | null;
  size_usd: number;
  qualified: boolean;
  external_direction?: "Up" | "Down" | null;
  external_return_bps?: number | null;
  forecast_source?: string | null;
  observed_min_c?: number | null;
  observed_max_c?: number | null;
  observation_count?: number;
  latest_observation_ts?: number | null;
  raw_p50?: number | null;
  station_bias_c?: number | null;
  local_anchor_c?: number | null;
  model_disagreement_c?: number | null;
  forecast_confidence?: number | null;
  forecast_age_sec?: number;
  station_id?: string | null;
  station_name?: string | null;
  resolution_source?: string | null;
  fees_enabled?: boolean;
  rewards_min_size?: number;
  rewards_max_spread?: number;
  rewards_daily_rate?: number;
  ts: string;
}

export interface PaperOrder {
  order_id: string;
  market_id: string;
  title?: string;
  city?: string;
  day?: string;
  token_id: string;
  outcome: string;
  side: "BUY" | "SELL";
  price: number;
  minimum_tick_size?: number;
  tick_aligned?: boolean;
  current_bid?: number | null;
  current_ask?: number | null;
  distance_from_bid?: number | null;
  quote_age_sec?: number | null;
  size: number;
  remaining: number;
  created_ts: number;
  active_after_ts: number;
  queue_ahead: number;
  last_processed_quote_revision: string;
  last_trade_epoch: string;
  last_trade_sequence: number;
  last_trade_ts_ms: number;
  trade_diagnostics_started_ts: number;
  observed_trade_events: number;
  marketable_trade_events: number;
  marketable_trade_shares: number;
  queue_consumed_shares: number;
  last_marketable_trade_ts_ms: number;
  closed_ts: number;
  status: string;
  cancel_reason?: string;
  reward_eligible: boolean;
  reward_daily_rate: number;
  reward_min_size: number;
  reward_max_spread: number;
  reward_quote_started_ts: number;
  decision?: ExecutionDecision | null;
}

export interface BotEvent {
  id: string;
  kind: string;
  message: string;
  ts: string;
  data: Record<string, unknown>;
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

export interface PnlHistoryPayload {
  daily: DailyPnlHistory;
  at: DailyPnlTimestamps;
  last_ts: number;
  curve: PnlCurvePoint[];
}

export interface ReadinessCheck {
  name: string;
  passed: boolean;
  current: number | string;
  required: number | string;
}

export interface ReadinessReport {
  ready_for_live: boolean;
  checks: ReadinessCheck[];
  observed_daily_net_usd: number;
  target_daily_net_usd: number;
  target_progress: number;
  bank_usd: number;
}

export type ForwardVerdict =
  | "collecting"
  | "degraded"
  | "promising_unproven"
  | "ready_for_live";

export interface ForwardAlert {
  severity: "info" | "warning" | "critical";
  code: string;
  message: string;
}

export interface ForwardTestReport {
  generated_ts: number;
  session: {
    started_ts: number;
    age_sec: number;
    age_hours: number;
    observed_days: number;
  };
  verdict: ForwardVerdict;
  accounting: {
    bank_usd: number;
    equity_usd: number;
    realized_pnl_usd: number;
    unrealized_pnl_usd: number;
    net_pnl_usd: number;
    fees_paid_usd: number;
    deployed_usd: number;
    reserved_usd: number;
    open_markets: number;
    closed_markets: number;
    official_settlements: number;
    marked_profit_factor: number;
    drawdown_pct: number;
    max_drawdown_pct: number;
  };
  execution: ExecutionMetrics & {
    maker_orders: MakerOrderMetrics & {
      placements_per_hour: number;
      cancellations_per_hour: number;
      cancel_to_fill_event_ratio: number | null;
    };
  };
  evidence: {
    actual_fill_markout_30m: MarkoutHorizon;
    hypothetical_unfilled_quote_markout_30m: MarkoutHorizon;
    calibration: DecisionCalibration;
    warning: string;
  };
  readiness: {
    ready_for_live: boolean;
    passed_checks: number;
    total_checks: number;
    checks: ReadinessCheck[];
  };
  health: {
    worker_status: string;
    mode: string;
    last_cycle_age_sec: number | null;
    ws_connected?: boolean;
    ws_last_message_age_sec?: number;
    ws_reconnects?: number;
    http_retries?: number;
    open_orders_checked?: number;
    invalid_open_order_ticks?: number;
    open_orders_missing_quotes?: number;
    open_orders_with_stale_quotes?: number;
    crossed_open_orders_over_30s?: number;
    max_open_order_quote_age_sec?: number;
    research_backend?: string;
    research_write_failures?: number;
    research_last_error?: string;
    research_database_configured?: boolean;
  };
  alerts: ForwardAlert[];
}
