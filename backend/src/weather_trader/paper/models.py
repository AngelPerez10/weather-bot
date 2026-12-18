from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PaperSignal(BaseModel):
    model_config = ConfigDict(frozen=True)
    signal_id: str
    market_id: str
    token_id: str
    title: str
    city: str
    target_date: date
    outcome: Literal["Yes", "No"]
    generated_at: datetime
    model_probability: Decimal
    ask_price: Decimal
    fair_price: Decimal
    net_edge: Decimal
    expected_value: Decimal
    weather_age_seconds: int
    observed_extreme: Decimal
    observed_unit: str
    model_version: str
    tz: str | None = None
    market_mid_probability: Decimal | None = Field(default=None, ge=0, le=1)
    taker_fee_rate: Decimal | None = Field(default=None, ge=0, le=1)
    allowed: bool
    reasons: tuple[str, ...]
    entry_budget: Decimal | None = None
    entry_minimum_cost: Decimal | None = None
    entry_block: str | None = None
    station_id: str = ""
    raw_model_probability: Decimal | None = None
    calibration_samples: int = 0
    quick_exit_probability: Decimal = Decimal("0.5")
    quick_exit_expected_seconds: Decimal = Decimal(300)
    quick_exit_sample_count: int = 0
    quick_exit_probability_5s: Decimal = Decimal("0.05")
    quick_exit_probability_15s: Decimal = Decimal("0.10")
    quick_exit_probability_60s: Decimal = Decimal("0.20")
    quick_exit_probability_300s: Decimal = Decimal("0.35")
    rapid_exit_tier: Literal["not_ready", "bootstrap", "confirmed", "first_mover"] = (
        "not_ready"
    )
    passive_burst_context: str = "w0-d0-b0-q0-s0"
    passive_burst_samples: int = 0
    passive_burst_ready: bool = False
    burst_ask_discount: Decimal = Decimal(0)
    burst_buy_acceleration: Decimal = Decimal(0)
    burst_exit_queue_reduction: Decimal = Decimal(0)
    burst_sibling_moves: int = 0
    recent_buy_flow_shares: Decimal = Decimal(0)
    visible_exit_queue_shares: Decimal = Decimal(0)
    projected_exit_seconds: Decimal = Decimal(900)
    provider_delay_seconds: int | None = None
    detection_delay_seconds: int | None = None
    weather_observed_at: datetime | None = None
    observation_to_receive_seconds: int | None = None
    decision_after_receive_seconds: int | None = None
    # Ranking-only preference learned from the reference wallet's local-time
    # distribution. It never bypasses probability, edge, weather or book gates.
    local_time_priority: Decimal = Decimal(0)
    first_mover_observation: bool = False
    observation_source: str = ""
    first_mover_tier: Literal["none", "contractual", "two_source", "single_source"] = (
        "none"
    )
    confirming_sources: tuple[str, ...] = ()
    primary_source_disagreement: bool = False
    # True only for an entry admitted on forecast confidence rather than a
    # sealed, irreversible outcome. Unlike a monotonic entry, the position
    # can still lose if the forecast is the rare miss, so sizing must cap it
    # separately rather than let it use the full per-order budget.
    probabilistic_entry: bool = False
    # The entry rests on a bid we post into a book with no seller, not on an
    # ask we take. Carried so the order builder can use the higher maker
    # ceiling and the lane's own notional cap.
    sealed_maker_entry: bool = False
    # True when the sealed/irreversible verdict rests on exactly one
    # unconfirmed station report (up to 30 minutes old) rather than the
    # primary contractual source or two independent feeds agreeing. One bad
    # reading from that single source is then the entire basis for the
    # trade, so sizing caps it the same way as a forecast-only entry.
    single_source_monotonic_entry: bool = False
    # True when a sealed (monotonic-confirmed) entry was allowed through a
    # thin/wide book because it will be held to resolution rather than flipped
    # at 0.99. Sizing caps it small so a thin book can absorb the fill.
    hold_to_resolution_entry: bool = False

    def reject_entry(
        self,
        reason: str,
        *,
        budget: Decimal | None = None,
        minimum: Decimal | None = None,
    ) -> PaperSignal:
        """Keep the market evidence but report the final execution decision."""
        return self.model_copy(update={
            "allowed": False,
            "reasons": tuple(dict.fromkeys((*self.reasons, reason))),
            "entry_block": reason,
            "entry_budget": budget,
            "entry_minimum_cost": minimum,
        })


class PaperOrder(BaseModel):
    model_config = ConfigDict(frozen=True)
    order_id: str
    signal_id: str
    market_id: str
    token_id: str
    title: str
    city: str
    target_date: date
    outcome: Literal["Yes", "No"]
    side: Literal["BUY", "SELL"]
    purpose: Literal["ENTRY", "EXIT_98", "EXIT_99"]
    limit_price: Decimal
    original_shares: Decimal
    remaining_shares: Decimal
    queue_ahead_shares: Decimal
    submitted_at: datetime
    expires_at: datetime
    aggressive_after: datetime | None = None
    taker_consumed_depth: dict[Decimal, Decimal] = Field(default_factory=dict)
    taker_only: bool = False
    model_probability: Decimal = Decimal("0.999")
    taker_fee_rate: Decimal | None = Field(default=None, ge=0, le=1)
    minimum_entry_price: Decimal = Decimal("0.88")
    max_entry_price: Decimal = Decimal("0.98")
    expiry_reason: Literal["maker_ttl_expired", "weather_data_stale"] = (
        "maker_ttl_expired"
    )
    book_hash_at_submit: str | None = None
    contract_fingerprint: str | None = None
    last_level_size: Decimal = Decimal(0)
    status: Literal["OPEN", "PARTIAL", "FILLED", "CANCELLED", "EXPIRED"] = "OPEN"
    cancel_reason: str | None = None
    station_id: str = ""
    quick_exit_probability: Decimal = Decimal("0.5")
    quick_exit_expected_seconds: Decimal = Decimal(300)
    first_mover_tier: Literal["none", "contractual", "two_source", "single_source"] = (
        "none"
    )
    confirming_sources: tuple[str, ...] = ()
    # Whether the entry rested on a physical, irreversible reading rather than a
    # forecast. Only such an order can be invalidated by the station reversing,
    # so this records which revalidation applies while the bid sits in the book.
    # Defaults to False so an older checkpoint reloads without the stricter
    # check firing on orders that never claimed a seal.
    monotonic_at_submit: bool = False
    # The same ranking score `_evaluate_entries` uses to sort candidates within
    # one call, carried onto the resulting order so a *later* signal (arriving
    # in its own separate call, possibly seconds afterward) can be compared
    # against it -- see `_preempt_for_better_signal`. Defaults to the lowest
    # possible score so an older checkpoint reloads with orders that are
    # eligible to be preempted rather than accidentally protected.
    reference_score: Decimal = Decimal(-999)
    # True for a sealed-settlement-taker fill: bought an ask up to ~0.995 on
    # an already-sealed outcome specifically to hold for the 1.00 settlement
    # (see paper_sealed_settlement_*), not to flip back to a market buyer for
    # a fraction of a cent. Distinct from hold_to_resolution_entry (a cheap,
    # <=0.94 entry) where flipping at ~0.99 already captures most of the
    # available edge and recycling the capital quickly is the better trade.
    # Carried onto the resulting position so `_arm_exit_orders` knows to skip
    # it. Defaults False so an older checkpoint reloads unaffected.
    sealed_settlement_entry: bool = False
    # A forecast-only entry (probabilistic lane). Its taker fills are judged by
    # that lane's own probability/edge, not the general 0.94/2.5c gate: with
    # the general one an order the lane approved could never fill and held its
    # capital until TTL (2026-11-23 review). False on older checkpoints.
    probabilistic_entry: bool = False


class PaperPosition(BaseModel):
    model_config = ConfigDict(frozen=True)
    position_id: str
    market_id: str
    token_id: str
    title: str
    city: str
    target_date: date
    outcome: Literal["Yes", "No"]
    opened_at: datetime
    shares: Decimal
    average_entry: Decimal
    cost_basis: Decimal
    mark_price: Decimal
    unrealized_pnl: Decimal
    entry_fees: Decimal = Decimal(0)
    taker_fee_rate: Decimal | None = Field(default=None, ge=0, le=1)
    realized_pnl: Decimal = Decimal(0)
    first_exit_completed: bool = False
    # Paper representation of the full GTC SELL posted immediately after an
    # entry fill. Defaults keep older checkpoints backward-compatible.
    exit_order_submitted_at: datetime | None = None
    exit_order_price: Decimal = Decimal("0.99")
    exit_queue_ahead_shares: Decimal = Decimal(0)
    # Live order-book telemetry. These values are informational and defaulted
    # so checkpoints created by previous releases remain loadable.
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    exit_bid_depth: Decimal = Decimal(0)
    book_received_at: datetime | None = None
    exit_status: str = "waiting_for_book"
    station_id: str = ""
    model_probability: Decimal = Decimal("0.999")
    quick_exit_probability: Decimal = Decimal("0.5")
    quick_exit_expected_seconds: Decimal = Decimal(300)
    first_mover_tier: Literal["none", "contractual", "two_source", "single_source"] = (
        "none"
    )
    confirming_sources: tuple[str, ...] = ()
    # First timestamp at which the real best bid was seen at/below the stop
    # threshold, held continuously. Cleared the moment the bid recovers above
    # it, so one bad tick can never trigger the exit on its own.
    stop_loss_since: datetime | None = None
    # True for a sealed-settlement-taker fill (bought near 0.99 specifically
    # to hold for 1.00 settlement, not to flip). `_arm_exit_orders` skips
    # these so they are not sold back to a market buyer for a fraction of a
    # cent; the price stop-loss and `reconcile_closed_market` still
    # protect/settle them. Defaults False so an older checkpoint reloads
    # unaffected.
    sealed_settlement_entry: bool = False


class PaperClosedTrade(BaseModel):
    model_config = ConfigDict(frozen=True)
    trade_id: str
    market_id: str
    # Defaults keep checkpoints created before shadow-live reconciliation valid.
    token_id: str = ""
    title: str
    city: str
    target_date: date
    outcome: Literal["Yes", "No"]
    entry_average: Decimal
    exit_price: Decimal
    shares: Decimal
    pnl: Decimal
    closed_at: datetime
    reason: str
    opened_at: datetime | None = None
    hold_seconds: Decimal = Decimal(0)
    entry_fee: Decimal = Decimal(0)
    exit_fee: Decimal = Decimal(0)
    station_id: str = ""
    model_probability: Decimal = Decimal("0.999")
    first_mover_tier: Literal["none", "contractual", "two_source", "single_source"] = (
        "none"
    )
    confirming_sources: tuple[str, ...] = ()


class PaperRiskSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)
    enabled: bool
    daily_limit: Decimal
    per_order_limit: Decimal | None = None
    minimum_notional: Decimal
    realized_today: Decimal
    open_cost: Decimal
    reserved_buys: Decimal
    remaining: Decimal


class PaperAccount(BaseModel):
    model_config = ConfigDict(frozen=True)
    mode: Literal["paper_shadow"] = "paper_shadow"
    updated_at: datetime
    starting_bankroll: Decimal
    cash: Decimal
    equity: Decimal
    deploy_limit: Decimal
    reserve: Decimal
    unallocated_cash: Decimal
    deployed: Decimal
    reserved_for_orders: Decimal
    available_to_deploy: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    high_water_realized_profit: Decimal
    open_positions: int
    open_orders: int
    wins: int
    losses: int
    signals_today: int
    fills_today: int
    last_cycle_at: datetime | None = None
    last_weather_at: datetime | None = None
    last_error: str | None = None
