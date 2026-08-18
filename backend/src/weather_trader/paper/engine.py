from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from weather_trader.config import Settings
from weather_trader.domain.models import DiscoveredMarket, ResolutionSpec
from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.signals.gate import EntrySignalGate, SignalInput
from weather_trader.signals.intraday_model import IntradayMaximumNoModel
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    celsius_to_unit,
    yes_is_monotonically_certain,
    yes_is_monotonically_impossible,
)
from weather_trader.weather import EnsembleExtremeForecast

from .models import (
    PaperAccount,
    PaperClosedTrade,
    PaperOrder,
    PaperPosition,
    PaperSignal,
)


@dataclass(frozen=True)
class StationExtrema:
    station_id: str
    local_date: date
    maximum_celsius: Decimal
    minimum_celsius: Decimal
    latest_received_at: datetime
    latest_temperature_celsius: Decimal | None = None


@dataclass(frozen=True)
class PaperCandidate:
    market: DiscoveredMarket
    spec: ResolutionSpec
    represented: QuestionTemperatureRange
    extrema: StationExtrema
    token_id: str
    book: LocalOrderBook
    forecast: EnsembleExtremeForecast | None = None
    outcome: Literal["Yes", "No"] = "No"
    tick_size: Decimal = Decimal("0.01")
    min_order_size: Decimal = Decimal(5)


class PaperTradingEngine:
    """Stateful, deterministic paper/shadow portfolio. It cannot submit exchange orders."""

    model_version = "reference-style-local-clock-v4"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._gate = EntrySignalGate(
            min_probability=settings.paper_min_probability,
            min_edge=settings.paper_min_edge,
            max_weather_age_seconds=settings.paper_weather_max_age_seconds,
        )
        self._high_confidence_gate = EntrySignalGate(
            min_probability=settings.paper_high_confidence_min_probability,
            min_edge=settings.paper_high_confidence_min_net_edge,
            max_weather_age_seconds=settings.paper_weather_max_age_seconds,
        )
        self._intraday_model = IntradayMaximumNoModel()
        self.orders: dict[str, PaperOrder] = {}
        self.positions: dict[str, PaperPosition] = {}
        self.closed_trades: list[PaperClosedTrade] = []
        self.signals: list[PaperSignal] = []
        self.cash = settings.paper_bankroll
        self.realized_pnl = Decimal(0)
        self.high_water_realized_profit = Decimal(0)
        self.wins = 0
        self.losses = 0
        self.fills_today = 0
        self.last_cycle_at: datetime | None = None
        self.last_weather_at: datetime | None = None
        self.last_error: str | None = None

    def restore(
        self,
        *,
        cash: Decimal,
        realized_pnl: Decimal,
        high_water_realized_profit: Decimal,
        wins: int,
        losses: int,
        fills_today: int,
        orders: list[PaperOrder],
        positions: list[PaperPosition],
        closed_trades: list[PaperClosedTrade],
    ) -> None:
        self.cash = cash
        self.realized_pnl = realized_pnl
        self.high_water_realized_profit = high_water_realized_profit
        self.wins = wins
        self.losses = losses
        self.fills_today = fills_today
        self.orders = {item.order_id: item for item in orders}
        # Positions are addressed by market throughout the engine. Restoring
        # them by position_id made an open position impossible to update or
        # close normally after a service restart.
        self.positions = {item.market_id: item for item in positions}
        self.closed_trades = closed_trades

    def cycle(
        self,
        candidates: list[PaperCandidate],
        now: datetime | None = None,
        trades: list[MarketTrade] | None = None,
    ) -> tuple[bool, tuple[PaperSignal, ...]]:
        decision_time = now or datetime.now(UTC)
        books = {item.token_id: item.book for item in candidates}
        market_trades = trades or []
        before = self._portfolio_fingerprint()
        signal_start = len(self.signals)
        self._arm_exit_orders(books, decision_time)
        self._process_resting_exits(books, decision_time, market_trades)
        self._mark_and_exit(books, decision_time)
        self._process_orders(books, decision_time, market_trades)
        new_order_ids = self._evaluate_entries(candidates, decision_time)
        self._process_new_orders_and_exit(books, decision_time, new_order_ids)
        new_signals = tuple(self.signals[signal_start:])
        self._finish_cycle(decision_time)
        return self._portfolio_fingerprint() != before, new_signals

    def market_update(
        self,
        candidates: list[PaperCandidate],
        books: dict[str, LocalOrderBook],
        now: datetime | None = None,
        trades: list[MarketTrade] | None = None,
    ) -> tuple[bool, tuple[PaperSignal, ...]]:
        """React to one WebSocket update without waiting for the REST cycle."""

        decision_time = now or datetime.now(UTC)
        before = self._portfolio_fingerprint()
        signal_start = len(self.signals)
        market_trades = trades or []
        self._arm_exit_orders(books, decision_time)
        self._process_resting_exits(books, decision_time, market_trades)
        self._mark_and_exit(books, decision_time)
        self._process_orders(
            books,
            decision_time,
            market_trades,
            cancel_missing_books=False,
        )
        new_order_ids = self._evaluate_entries(candidates, decision_time)
        self._process_new_orders_and_exit(books, decision_time, new_order_ids)
        new_signals = tuple(self.signals[signal_start:])
        self._finish_cycle(decision_time)
        return self._portfolio_fingerprint() != before, new_signals

    def _evaluate_entries(
        self, candidates: list[PaperCandidate], decision_time: datetime
    ) -> set[str]:
        existing_markets = (
            {item.market_id for item in self.positions.values()}
            | {
                item.market_id
                for item in self.orders.values()
                if item.status in {"OPEN", "PARTIAL"}
            }
            | self._entered_markets_today(decision_time)
        )
        daily_entries = self._daily_entry_count(decision_time)
        new_order_ids: set[str] = set()
        anomaly_ceiling = self._settings.paper_anomaly_entry_ceiling
        anomaly_open_markets = sum(
            1
            for position in self.positions.values()
            if position.average_entry < anomaly_ceiling
        ) + sum(
            1
            for order in self.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
            and order.limit_price < anomaly_ceiling
        )
        value_open_markets = sum(
            1
            for position in self.positions.values()
            if anomaly_ceiling
            <= position.average_entry
            < self._settings.paper_fast_entry_floor
        ) + sum(
            1
            for order in self.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
            and anomaly_ceiling
            <= order.limit_price
            < self._settings.paper_fast_entry_floor
        )
        ranked: list[tuple[Decimal, str, PaperCandidate, PaperSignal]] = []
        for candidate in candidates:
            signal = self._signal(candidate, decision_time)
            self.signals.append(signal)
            if signal.allowed and candidate.market.market_id not in existing_markets:
                # The reference wallet's median buy is near 0.96. Ranking only
                # by edge systematically preferred cheap contracts, so favor
                # executable prices near that observed center while preserving
                # a small edge tie-breaker.
                distance = abs(
                    signal.ask_price - self._settings.paper_reference_target_entry
                )
                if signal.ask_price < anomaly_ceiling:
                    lane = "anomaly"
                elif signal.ask_price < self._settings.paper_fast_entry_floor:
                    lane = "value"
                else:
                    lane = "fast"
                # Do not give 97–98¢ contracts or already-prefilled exits a
                # special rank. Confidence, edge and similarity to the
                # reference price distribution decide across all lanes.
                lane_bonus = Decimal(0)
                reference_score = (
                    Decimal(1)
                    - distance
                    + signal.net_edge * Decimal("0.05")
                    + lane_bonus
                )
                ranked.append((reference_score, lane, candidate, signal))
        for _, lane, candidate, signal in sorted(
            ranked, key=lambda item: item[0], reverse=True
        ):
            if len(existing_markets) >= self._settings.paper_max_open_markets:
                break
            if daily_entries >= self._settings.paper_daily_entry_limit:
                break
            if self._available_to_deploy() < Decimal(1):
                break
            if (
                lane == "value"
                and value_open_markets
                >= self._settings.paper_max_value_open_markets
            ):
                continue
            if (
                lane == "anomaly"
                and anomaly_open_markets
                >= self._settings.paper_max_anomaly_open_markets
            ):
                continue
            order = self._entry_order(candidate, signal, decision_time)
            if order is not None:
                self.orders[order.order_id] = order
                new_order_ids.add(order.order_id)
                existing_markets.add(order.market_id)
                daily_entries += 1
                value_open_markets += int(lane == "value")
                anomaly_open_markets += int(lane == "anomaly")
        return new_order_ids

    def _process_new_orders_and_exit(
        self,
        books: dict[str, LocalOrderBook],
        decision_time: datetime,
        new_order_ids: set[str],
    ) -> None:
        # Newly created flash orders may cross real asks immediately. Process
        # them in the same decision tick and then consume a verified 0.99 bid.
        if new_order_ids:
            self._process_orders(
                books,
                decision_time,
                [],
                order_ids=new_order_ids,
            )
        self._arm_exit_orders(books, decision_time)
        self._mark_and_exit(books, decision_time)

    def _finish_cycle(self, decision_time: datetime) -> None:
        self.signals = self.signals[-1000:]
        self.last_cycle_at = decision_time
        self.last_error = None

    def _portfolio_fingerprint(self) -> tuple[object, ...]:
        return (
            self.cash,
            self.realized_pnl,
            tuple(
                sorted(
                    (order_id, order.status, order.remaining_shares)
                    for order_id, order in self.orders.items()
                )
            ),
            tuple(
                sorted(
                    (
                        market_id,
                        position.shares,
                        position.cost_basis,
                        position.exit_order_submitted_at,
                        position.exit_queue_ahead_shares,
                    )
                    for market_id, position in self.positions.items()
                )
            ),
            len(self.closed_trades),
        )

    def _signal(self, candidate: PaperCandidate, now: datetime) -> PaperSignal:
        impossible = yes_is_monotonically_impossible(
            candidate.represented,
            observed_maximum_celsius=candidate.extrema.maximum_celsius,
            observed_minimum_celsius=candidate.extrema.minimum_celsius,
            correction_buffer=self._settings.paper_monotonic_correction_buffer,
        )
        certain = yes_is_monotonically_certain(
            candidate.represented,
            observed_maximum_celsius=candidate.extrema.maximum_celsius,
            observed_minimum_celsius=candidate.extrema.minimum_celsius,
            correction_buffer=self._settings.paper_monotonic_correction_buffer,
        )
        local_hour = now.astimezone(ZoneInfo(candidate.spec.timezone or "UTC")).hour
        forecast_probability_yes = self._forecast_probability_yes(candidate)
        probability_no = (
            Decimal("0.999")
            if impossible
            else (
                Decimal("0.001")
                if certain
                else (
                    Decimal(1) - forecast_probability_yes
                    if forecast_probability_yes is not None
                    else min(
                        Decimal("0.995"),
                        self._intraday_model.probability_no(
                            represented=candidate.represented,
                            observed_maximum_celsius=candidate.extrema.maximum_celsius,
                            local_hour=local_hour,
                        ),
                    )
                )
            )
        )
        probability = (
            probability_no if candidate.outcome == "No" else Decimal(1) - probability_no
        )
        bid = candidate.book.best_bid
        ask = candidate.book.best_ask
        monotonic_confirmation = (candidate.outcome == "No" and impossible) or (
            candidate.outcome == "Yes" and certain
        )
        maker_quote = self._maker_limit(candidate.book, candidate.tick_size)
        anomaly_maker_quote = bool(
            monotonic_confirmation
            and maker_quote is not None
            and self._settings.paper_anomaly_entry_floor
            <= maker_quote
            < self._settings.paper_anomaly_entry_ceiling
            and (ask is None or ask > self._settings.paper_max_entry_price)
        )
        # Once the station has irreversibly crossed the contract boundary, a
        # small resting maker bid can wait for a temporary CLOB dislocation.
        # Ensemble-only forecasts are always evaluated at the executable ask.
        reference_price = (
            maker_quote
            if anomaly_maker_quote and maker_quote is not None
            else (ask if ask is not None else Decimal(1))
        )
        weather_age = max(
            0, int((now - candidate.extrema.latest_received_at).total_seconds())
        )
        spread = candidate.book.spread
        bid_depth = candidate.book.cumulative_depth("BUY", 5)
        final_exit_depth = candidate.book.bid_depth_at_or_above(
            self._settings.paper_exit_final
        )
        now_timestamp_ms = int(now.timestamp() * 1000)
        book_freshness_ms = candidate.book.received_at_ms
        if book_freshness_ms is None or book_freshness_ms > now_timestamp_ms + 1000:
            # Deterministic backtests may replay an exchange snapshot whose
            # decision clock predates the wall-clock receipt time.
            book_freshness_ms = candidate.book.timestamp_ms
        book_age_ms = (
            now_timestamp_ms - book_freshness_ms
            if book_freshness_ms is not None
            else None
        )
        entry_book_fresh = bool(
            book_age_ms is not None
            and -1000
            <= book_age_ms
            <= self._settings.paper_entry_book_max_age_seconds * 1000
        )
        gate = (
            self._high_confidence_gate
            if probability >= self._settings.paper_high_confidence_min_probability
            else self._gate
        )
        decision = gate.evaluate(
            SignalInput(
                model_probability=probability,
                # Entry selection is evaluated at executable liquidity.
                ask_price=reference_price,
                fees=self._taker_fee_per_share(reference_price),
                expected_slippage=Decimal(0),
                adverse_selection_penalty=Decimal("0.001"),
                data_uncertainty_penalty=Decimal("0.002"),
                weather_data_age_seconds=weather_age,
                resolution_confidence=(
                    Decimal("0.98")
                    if self._paper_spec_complete(candidate.spec)
                    else Decimal(0)
                ),
                exit_liquidity_satisfied=bid_depth >= candidate.min_order_size,
                maximum_spread_satisfied=(
                    spread is not None
                    and spread <= self._settings.paper_max_entry_spread
                )
                or anomaly_maker_quote
                or (ask is None and bid is not None),
                daily_loss_limit_reached=self.realized_pnl
                <= -(self._settings.paper_bankroll * Decimal("0.05")),
                market_loss_limit_reached=False,
                station_disagreement=False,
                rules_unchanged="rules_changed"
                not in candidate.market.no_trade_reasons,
                orderbook_synchronized=candidate.book.synchronized and entry_book_fresh,
            )
        )
        reasons = list(decision.reasons)
        if not entry_book_fresh:
            reasons.append("entry_book_stale")
        forecast_age = (
            max(0, int((now - candidate.forecast.generated_at).total_seconds()))
            if candidate.forecast is not None
            else self._settings.paper_forecast_max_age_seconds + 1
        )
        minimum_local_hour = (
            self._settings.paper_forecast_min_local_hour_maximum
            if candidate.represented.kind == "maximum"
            else self._settings.paper_forecast_min_local_hour_minimum
        )
        forecast_window_open = local_hour >= minimum_local_hour
        forecast_confirmation = bool(
            candidate.forecast is not None
            and forecast_probability_yes is not None
            and forecast_window_open
            and candidate.forecast.member_count
            >= self._settings.paper_forecast_min_members
            and candidate.forecast.model_count
            >= self._settings.paper_forecast_min_models
            and forecast_age <= self._settings.paper_forecast_max_age_seconds
            and probability >= self._settings.paper_forecast_min_probability
        )
        if candidate.forecast is not None and candidate.forecast.bias_capped:
            reasons.append("ensemble_bias_capped")
        confirmation_satisfied = monotonic_confirmation or (
            not self._settings.paper_require_monotonic_confirmation
            and self._settings.paper_allow_ensemble_confirmation
            and forecast_confirmation
        )
        # Forecast-only entries remain eligible across the reference's observed
        # 70-98.5c range when the ensemble is fresh, unanimous enough and the
        # executable price has positive net value. The price itself is not a
        # substitute for confidence; cheap signals still fail closed below the
        # ensemble probability/edge gates.
        value_entry = reference_price < self._settings.paper_reference_target_entry
        value_confirmation_satisfied = (
            not value_entry
            or monotonic_confirmation
            or (
                forecast_confirmation
                and probability >= self._settings.paper_forecast_min_probability
                and decision.expected_value > 0
            )
        )
        if not value_confirmation_satisfied:
            reasons.append("value_entry_requires_monotonic_confirmation")
        style_floor = (
            min(
                self._settings.paper_monotonic_entry_floor,
                self._settings.paper_anomaly_entry_floor,
            )
            if monotonic_confirmation
            else (
                self._settings.paper_ensemble_entry_floor
                if forecast_confirmation
                else self._settings.paper_reference_entry_floor
            )
        )
        if reference_price < style_floor:
            reasons.append("entry_price_below_reference_style_floor")
        if not monotonic_confirmation:
            reasons.append("intraday_probability_not_monotonic_confirmation")
            if self._settings.paper_require_monotonic_confirmation:
                reasons.append("monotonic_confirmation_required")
            if candidate.forecast is None:
                reasons.append("ensemble_forecast_unavailable")
            elif not forecast_window_open:
                reasons.append("ensemble_local_entry_window_not_open")
            elif (
                candidate.forecast.member_count
                < self._settings.paper_forecast_min_members
            ):
                reasons.append("ensemble_members_insufficient")
            elif (
                candidate.forecast.model_count
                < self._settings.paper_forecast_min_models
            ):
                reasons.append("ensemble_models_insufficient")
            elif forecast_age > self._settings.paper_forecast_max_age_seconds:
                reasons.append("ensemble_forecast_stale")
            elif probability < self._settings.paper_forecast_min_probability:
                reasons.append("ensemble_probability_below_threshold")
            if not confirmation_satisfied:
                reasons.append("high_confidence_confirmation_required")
        strict_price_entry = reference_price > Decimal("0.98")
        fast_exit_ready = final_exit_depth >= candidate.min_order_size
        # A low ask and a 0.99 bid cannot coexist in a valid same-token book.
        # Requiring the 0.99 buyer before every entry therefore eliminated the
        # reference-style irreversible lane. Exempt only direct irreversible
        # fills at 98¢ or less; forecast-only and >98¢ entries retain the gate.
        irreversible_flash_entry = bool(
            monotonic_confirmation
            and self._settings.paper_monotonic_flash_entry
            and reference_price <= Decimal("0.98")
        )
        prefilled_exit_required = bool(
            self._settings.paper_require_fast_exit_liquidity
            and not irreversible_flash_entry
        )
        if prefilled_exit_required and not fast_exit_ready:
            reasons.append("fast_exit_liquidity_insufficient")
        round_trip_net = (
            self._settings.paper_exit_final
            - self._exit_fee_per_share(self._settings.paper_exit_final)
            - reference_price
            - self._taker_fee_per_share(reference_price)
        )
        strict_price_criteria = True
        if strict_price_entry and probability < Decimal("0.999"):
            reasons.append("price_985_requires_probability_0.999")
            strict_price_criteria = False
        if strict_price_entry and round_trip_net <= 0:
            reasons.append("price_985_has_no_net_round_trip_profit")
            strict_price_criteria = False
        signal_id = self._id(
            candidate.market.market_id, candidate.token_id, now.isoformat()
        )
        observed = (
            celsius_to_unit(
                candidate.extrema.maximum_celsius, candidate.represented.unit
            )
            if candidate.represented.kind == "maximum"
            else celsius_to_unit(
                candidate.extrema.minimum_celsius, candidate.represented.unit
            )
        )
        return PaperSignal(
            signal_id=signal_id,
            market_id=candidate.market.market_id,
            token_id=candidate.token_id,
            title=candidate.market.question,
            city=candidate.spec.city or "Unknown",
            target_date=candidate.spec.local_date or candidate.extrema.local_date,
            outcome=candidate.outcome,
            generated_at=now,
            model_probability=probability,
            ask_price=reference_price,
            fair_price=decision.fair_price,
            net_edge=decision.net_edge,
            expected_value=decision.expected_value,
            weather_age_seconds=weather_age,
            observed_extreme=observed,
            observed_unit=candidate.represented.unit,
            model_version=(
                self.model_version
                if monotonic_confirmation
                else (
                    candidate.forecast.model_version
                    if forecast_confirmation and candidate.forecast is not None
                    else self._intraday_model.version
                )
            ),
            allowed=(
                decision.allowed
                and reference_price >= style_floor
                and confirmation_satisfied
                and value_confirmation_satisfied
                and (not prefilled_exit_required or fast_exit_ready)
                and strict_price_criteria
            ),
            reasons=tuple(sorted(set(reasons))),
        )

    @staticmethod
    def _forecast_probability_yes(candidate: PaperCandidate) -> Decimal | None:
        forecast = candidate.forecast
        if forecast is None or forecast.local_date != candidate.extrema.local_date:
            return None
        extremes = (
            forecast.member_maxima_celsius
            if candidate.represented.kind == "maximum"
            else forecast.member_minima_celsius
        )
        if not extremes:
            return None
        successes = 0
        for extreme in extremes:
            rounded = celsius_to_unit(
                extreme, candidate.represented.unit
            ).to_integral_value(rounding=ROUND_HALF_UP)
            if (
                candidate.represented.lower is None
                or rounded >= candidate.represented.lower
            ) and (
                candidate.represented.upper is None
                or rounded <= candidate.represented.upper
            ):
                successes += 1
        # Jeffreys-style smoothing prevents a finite ensemble from claiming
        # literal certainty while allowing 119/119 agreement to exceed 0.995.
        return (Decimal(successes) + Decimal("0.5")) / (
            Decimal(len(extremes)) + Decimal(1)
        )

    def _entry_order(
        self, candidate: PaperCandidate, signal: PaperSignal, now: datetime
    ) -> PaperOrder | None:
        ask = candidate.book.best_ask
        limit = self._maker_limit(candidate.book, candidate.tick_size)
        if limit is None or limit <= 0 or (ask is not None and limit >= ask):
            return None
        style_floor = (
            min(
                self._settings.paper_monotonic_entry_floor,
                self._settings.paper_anomaly_entry_floor,
            )
            if signal.model_version == self.model_version
            else (
                self._settings.paper_ensemble_entry_floor
                if signal.model_version != self._intraday_model.version
                else self._settings.paper_reference_entry_floor
            )
        )
        city_deployed = sum(
            (
                position.cost_basis
                for position in self.positions.values()
                if position.city == signal.city
            ),
            Decimal(0),
        ) + sum(
            (
                self._reserved_cost(order)
                for order in self.orders.values()
                if order.city == signal.city and order.status in {"OPEN", "PARTIAL"}
            ),
            Decimal(0),
        )
        anomaly_entry = bool(
            signal.model_version == self.model_version
            and min(limit, ask if ask is not None else limit)
            < self._settings.paper_anomaly_entry_ceiling
        )
        budget = min(
            self._max_order_notional(),
            (
                self._settings.paper_anomaly_max_order_notional
                if anomaly_entry
                else self._max_order_notional()
            ),
            self._available_to_deploy(),
            max(Decimal(0), self._settings.paper_max_city_notional - city_deployed),
        )
        exit_depth = candidate.book.bid_depth_at_or_above(
            self._settings.paper_exit_final
        )
        entry_depth = candidate.book.ask_depth_between(
            style_floor, self._settings.paper_max_entry_price
        )
        fast_capacity = min(exit_depth, entry_depth)
        fast_exit_ready = bool(
            ask is not None
            and style_floor <= ask <= self._settings.paper_max_entry_price
            and fast_capacity >= candidate.min_order_size
        )
        monotonic_flash_ready = bool(
            self._settings.paper_monotonic_flash_entry
            and signal.model_version == self.model_version
            and ask is not None
            and style_floor <= ask <= self._settings.paper_max_entry_price
            and (
                ask <= Decimal("0.98")
                or fast_capacity >= candidate.min_order_size
            )
        )
        forecast_model = signal.model_version not in {
            self.model_version,
            self._intraday_model.version,
        }
        forecast_round_trip_net = (
            self._settings.paper_exit_final
            - self._exit_fee_per_share(self._settings.paper_exit_final)
            - (ask if ask is not None else Decimal(1))
            - self._taker_fee_per_share(ask if ask is not None else Decimal(1))
        )
        forecast_flash_ready = bool(
            self._settings.paper_forecast_flash_entry
            and forecast_model
            and signal.model_probability
            >= self._settings.paper_forecast_min_probability
            and ask is not None
            and style_floor
            <= ask
            <= self._settings.paper_max_entry_price
            and entry_depth >= candidate.min_order_size
            and forecast_round_trip_net > 0
        )
        immediate_entry = fast_exit_ready or monotonic_flash_ready or forecast_flash_ready
        if immediate_entry and ask is not None:
            entry_all_in_price = ask + self._taker_fee_per_share(ask)
            executable_capacity = fast_capacity if fast_exit_ready else entry_depth
            shares = min(budget / entry_all_in_price, executable_capacity).quantize(
                Decimal("0.0001"), rounding=ROUND_DOWN
            )
            if (
                shares < candidate.min_order_size
                or shares * entry_all_in_price + Decimal("0.01")
                < self._settings.paper_min_order_notional
            ):
                return None
            # A verified 0.99 exit turns this into a short-lived taker entry.
            limit = ask
        else:
            if self._settings.paper_require_fast_exit_liquidity:
                return None
            sizing_price = limit if anomaly_entry else self._settings.paper_max_entry_price
            maximum_all_in_price = sizing_price + self._taker_fee_per_share(sizing_price)
            shares = (budget / maximum_all_in_price).quantize(
                Decimal("0.0001"), rounding=ROUND_DOWN
            )
            if (
                shares < candidate.min_order_size
                or shares * maximum_all_in_price + Decimal("0.01")
                < self._settings.paper_min_order_notional
            ):
                return None
        if limit < style_floor:
            return None
        if not immediate_entry and ask is not None and limit >= ask:
            return None
        queue = (
            Decimal(0)
            if immediate_entry
            else candidate.book.bids.get(limit, Decimal(0))
        )
        order_id = self._id(signal.signal_id, "ENTRY", str(limit), str(shares))
        ttl_deadline = now + timedelta(seconds=self._settings.paper_order_ttl_seconds)
        weather_deadline = candidate.extrema.latest_received_at + timedelta(
            seconds=self._settings.paper_weather_max_age_seconds
        )
        expires_at = min(ttl_deadline, weather_deadline)
        expiry_reason: Literal["maker_ttl_expired", "weather_data_stale"] = (
            "weather_data_stale"
            if weather_deadline <= ttl_deadline
            else "maker_ttl_expired"
        )
        return PaperOrder(
            order_id=order_id,
            signal_id=signal.signal_id,
            market_id=signal.market_id,
            token_id=signal.token_id,
            title=signal.title,
            city=signal.city,
            target_date=signal.target_date,
            outcome=signal.outcome,
            side="BUY",
            purpose="ENTRY",
            limit_price=limit,
            original_shares=shares,
            remaining_shares=shares,
            queue_ahead_shares=queue,
            submitted_at=now,
            expires_at=expires_at,
            aggressive_after=(
                None
                if anomaly_entry and not monotonic_flash_ready
                else (
                    now
                    if immediate_entry
                    else now
                    + timedelta(seconds=self._settings.paper_aggressive_after_seconds)
                )
            ),
            model_probability=signal.model_probability,
            minimum_entry_price=style_floor,
            max_entry_price=(
                limit if anomaly_entry else self._settings.paper_max_entry_price
            ),
            expiry_reason=expiry_reason,
            book_hash_at_submit=candidate.book.snapshot_hash,
            last_level_size=candidate.book.bids.get(limit, Decimal(0)),
        )

    def _process_orders(
        self,
        books: dict[str, LocalOrderBook],
        now: datetime,
        trades: list[MarketTrade],
        *,
        order_ids: set[str] | None = None,
        cancel_missing_books: bool = True,
    ) -> None:
        for order_id, order in list(self.orders.items()):
            if order_ids is not None and order_id not in order_ids:
                continue
            if order.status not in {"OPEN", "PARTIAL"}:
                continue
            if order.side != "BUY" or order.purpose != "ENTRY":
                continue
            if now >= order.expires_at:
                self.orders[order_id] = order.model_copy(
                    update={"status": "EXPIRED", "cancel_reason": order.expiry_reason}
                )
                continue
            book = books.get(order.token_id)
            if book is None or not book.synchronized:
                if not cancel_missing_books:
                    continue
                self.orders[order_id] = order.model_copy(
                    update={
                        "status": "CANCELLED",
                        "cancel_reason": "orderbook_unavailable",
                    }
                )
                continue
            current_level = book.bids.get(order.limit_price, Decimal(0))
            queue = order.queue_ahead_shares
            executable = Decimal(0)
            for trade in trades:
                if (
                    trade.token_id != order.token_id
                    or trade.side != "SELL"
                    or trade.traded_at < order.submitted_at
                    or trade.price > order.limit_price
                ):
                    continue
                if trade.price < order.limit_price:
                    executable = order.remaining_shares
                    queue = Decimal(0)
                    break
                queue_consumed = min(queue, trade.size)
                queue -= queue_consumed
                executable += max(Decimal(0), trade.size - queue_consumed)
            filled = min(order.remaining_shares, executable)
            if filled > 0 and not self._fill_entry(
                order,
                filled,
                order.limit_price,
                now,
                taker=False,
            ):
                filled = Decimal(0)
            remaining_after_maker = order.remaining_shares - filled
            if (
                remaining_after_maker > 0
                and order.aggressive_after is not None
                and now >= order.aggressive_after
            ):
                for price, available in sorted(book.asks.items()):
                    if price > order.max_entry_price:
                        break
                    if price < order.minimum_entry_price:
                        continue
                    fee = self._taker_fee_per_share(price)
                    net_edge = order.model_probability - price - fee - Decimal("0.003")
                    high_confidence = (
                        order.model_probability
                        >= self._settings.paper_high_confidence_min_probability
                    )
                    required_edge = (
                        self._settings.paper_high_confidence_min_net_edge
                        if high_confidence
                        else self._settings.paper_min_edge
                    )
                    if (
                        order.model_probability < self._settings.paper_min_probability
                        or net_edge < required_edge
                    ):
                        continue
                    taker_shares = min(remaining_after_maker, available)
                    if taker_shares <= 0 or not self._fill_entry(
                        order,
                        taker_shares,
                        price,
                        now,
                        taker=True,
                    ):
                        break
                    filled += taker_shares
                    remaining_after_maker -= taker_shares
                    if remaining_after_maker <= 0:
                        break
            remaining = order.remaining_shares - filled
            status = (
                "FILLED"
                if remaining == 0
                else ("PARTIAL" if filled > 0 else order.status)
            )
            self.orders[order_id] = order.model_copy(
                update={
                    "remaining_shares": remaining,
                    "queue_ahead_shares": queue,
                    "last_level_size": current_level,
                    "status": status,
                }
            )

    def _fill_entry(
        self,
        order: PaperOrder,
        shares: Decimal,
        price: Decimal,
        now: datetime,
        *,
        taker: bool,
    ) -> bool:
        fee = shares * self._taker_fee_per_share(price) if taker else Decimal(0)
        cost = shares * price + fee
        if cost > self.cash:
            return False
        self.cash -= cost
        self.fills_today += 1
        position = self.positions.get(order.market_id)
        if position is None:
            self.positions[order.market_id] = PaperPosition(
                position_id=self._id("position", order.market_id),
                market_id=order.market_id,
                token_id=order.token_id,
                title=order.title,
                city=order.city,
                target_date=order.target_date,
                outcome=order.outcome,
                opened_at=now,
                shares=shares,
                average_entry=cost / shares,
                cost_basis=cost,
                mark_price=price,
                unrealized_pnl=Decimal(0),
                entry_fees=fee,
            )
            return True
        total_shares = position.shares + shares
        total_cost = position.cost_basis + cost
        self.positions[order.market_id] = position.model_copy(
            update={
                "shares": total_shares,
                "cost_basis": total_cost,
                "average_entry": total_cost / total_shares,
                "entry_fees": position.entry_fees + fee,
                # A partial follow-on fill changes the inventory. Model the
                # live cancel/replace by re-arming one full-size 0.99 exit.
                "exit_order_submitted_at": None,
                "exit_queue_ahead_shares": Decimal(0),
            }
        )
        return True

    def _arm_exit_orders(
        self, books: dict[str, LocalOrderBook], now: datetime
    ) -> None:
        """Post a paper GTC SELL for 100% of every filled position at 0.99."""

        target = self._settings.paper_exit_final
        for market_id, position in list(self.positions.items()):
            if position.exit_order_submitted_at is not None:
                continue
            book = books.get(position.token_id)
            queue_ahead = (
                book.ask_depth_at_or_below(target)
                if book is not None and book.synchronized
                else Decimal(0)
            )
            self.positions[market_id] = position.model_copy(
                update={
                    "exit_order_submitted_at": now,
                    "exit_order_price": target,
                    "exit_queue_ahead_shares": queue_ahead,
                }
            )

    def _process_resting_exits(
        self,
        books: dict[str, LocalOrderBook],
        now: datetime,
        trades: list[MarketTrade],
    ) -> int:
        """Fill the full resting 0.99 exit only after auditable BUY flow."""

        closed = 0
        target = self._settings.paper_exit_final
        for market_id, position in list(self.positions.items()):
            submitted_at = position.exit_order_submitted_at
            if submitted_at is None:
                continue
            if (
                now - position.opened_at
            ).total_seconds() < self._settings.paper_exit_confirmation_seconds:
                continue
            queue = position.exit_queue_ahead_shares
            executable = Decimal(0)
            for trade in trades:
                if (
                    trade.token_id != position.token_id
                    or trade.side != "BUY"
                    or trade.traded_at < submitted_at
                    or trade.price < target
                ):
                    continue
                consumed = min(queue, trade.size)
                queue -= consumed
                executable += max(Decimal(0), trade.size - consumed)
            book = books.get(position.token_id)
            if book is not None and book.synchronized:
                # A cancellation ahead of our resting paper order shortens the
                # real FIFO queue even when no trade event is emitted. Never
                # increase the queue here: newly displayed asks arrived behind
                # an already-posted 0.99 order.
                queue = min(
                    queue,
                    book.ask_depth_at_or_below(position.exit_order_price),
                )
            if executable >= position.shares:
                self._close(
                    market_id,
                    position,
                    position.shares,
                    target,
                    now,
                    "full_gtc_exit_0.99",
                )
                closed += 1
            elif queue != position.exit_queue_ahead_shares:
                self.positions[market_id] = position.model_copy(
                    update={"exit_queue_ahead_shares": queue}
                )
        return closed

    def reprice_and_exit(
        self, books: dict[str, LocalOrderBook], now: datetime | None = None
    ) -> int:
        """React to fresh books and close only against full real 0.99 depth."""

        return self._mark_and_exit(books, now or datetime.now(UTC))

    def _mark_and_exit(self, books: dict[str, LocalOrderBook], now: datetime) -> int:
        closed = 0
        for market_id, position in list(self.positions.items()):
            book = books.get(position.token_id)
            if book is None or not book.synchronized:
                continue
            target = position.exit_order_price
            best_bid = book.best_bid
            best_ask = book.best_ask
            mark = best_bid if best_bid is not None else position.mark_price
            exit_depth = book.bid_depth_at_or_above(target)
            received_at_ms = book.received_at_ms or book.timestamp_ms
            received_at = (
                datetime.fromtimestamp(received_at_ms / 1000, UTC)
                if received_at_ms is not None
                else None
            )
            updated = position.model_copy(
                update={
                    "mark_price": mark,
                    "unrealized_pnl": position.shares * mark
                    - self._exit_fee(position.shares, mark)
                    - position.cost_basis,
                    "best_bid": best_bid,
                    "best_ask": best_ask,
                    "exit_bid_depth": exit_depth,
                    "book_received_at": received_at,
                }
            )
            opened_timestamp_ms = int(position.opened_at.timestamp() * 1000)
            now_timestamp_ms = int(now.timestamp() * 1000)
            book_freshness_ms = book.received_at_ms
            if (
                book_freshness_ms is None
                or book_freshness_ms > now_timestamp_ms + 1000
            ):
                book_freshness_ms = book.timestamp_ms
            book_age_ms = (
                now_timestamp_ms - book_freshness_ms
                if book_freshness_ms is not None
                else None
            )
            confirmation_elapsed = (
                now - position.opened_at
            ).total_seconds() >= self._settings.paper_exit_confirmation_seconds
            fresh_post_entry_book = bool(
                book_freshness_ms is not None
                and book_freshness_ms > opened_timestamp_ms
                and book_age_ms is not None
                and -1000
                <= book_age_ms
                <= self._settings.paper_exit_book_max_age_seconds * 1000
            )
            if not confirmation_elapsed:
                exit_status = "confirming_entry"
            elif not fresh_post_entry_book:
                exit_status = "waiting_fresh_book"
            elif best_bid is None or best_bid < target:
                exit_status = "waiting_buyer_0.99"
            elif exit_depth < updated.shares:
                exit_status = "waiting_full_depth_0.99"
            else:
                exit_status = "executable_0.99"
            updated = updated.model_copy(update={"exit_status": exit_status})
            if (
                best_bid is not None
                and best_bid >= target
                and exit_depth >= updated.shares
                and confirmation_elapsed
                and fresh_post_entry_book
            ):
                # Liquidate the complete position only at the reference's
                # final target after a separately refreshed book confirms the
                # FOK-sized buyer. The entry snapshot cannot fill both legs.
                self._close(
                    market_id,
                    updated,
                    updated.shares,
                    target,
                    now,
                    "full_exit_0.99",
                )
                closed += 1
            else:
                self.positions[market_id] = updated
        return closed

    def _close(
        self,
        market_id: str,
        position: PaperPosition,
        shares: Decimal,
        price: Decimal,
        now: datetime,
        reason: str,
    ) -> None:
        if shares <= 0:
            return
        allocated_cost = position.cost_basis * shares / position.shares
        allocated_entry_fee = position.entry_fees * shares / position.shares
        exit_fee = self._exit_fee(shares, price)
        proceeds = shares * price - exit_fee
        pnl = proceeds - allocated_cost
        self.cash += proceeds
        self.realized_pnl += pnl
        self.high_water_realized_profit = max(
            self.high_water_realized_profit, self.realized_pnl, Decimal(0)
        )
        self.wins += int(pnl > 0)
        self.losses += int(pnl < 0)
        self.fills_today += 1
        self.closed_trades.append(
            PaperClosedTrade(
                trade_id=self._id(market_id, now.isoformat(), str(shares)),
                market_id=market_id,
                title=position.title,
                city=position.city,
                target_date=position.target_date,
                outcome=position.outcome,
                entry_average=position.average_entry,
                exit_price=price,
                shares=shares,
                pnl=pnl,
                closed_at=now,
                reason=reason,
                opened_at=position.opened_at,
                hold_seconds=Decimal(str((now - position.opened_at).total_seconds())),
                entry_fee=allocated_entry_fee,
                exit_fee=exit_fee,
            )
        )
        remaining = position.shares - shares
        if remaining <= 0:
            del self.positions[market_id]
        else:
            remaining_cost = position.cost_basis - allocated_cost
            remaining_entry_fees = position.entry_fees - allocated_entry_fee
            self.positions[market_id] = position.model_copy(
                update={
                    "shares": remaining,
                    "cost_basis": remaining_cost,
                    "entry_fees": remaining_entry_fees,
                    "mark_price": price,
                    "unrealized_pnl": remaining * price
                    - self._exit_fee(remaining, price)
                    - remaining_cost,
                    "realized_pnl": position.realized_pnl + pnl,
                    "first_exit_completed": True,
                }
            )

    def account(self, now: datetime | None = None) -> PaperAccount:
        timestamp = now or datetime.now(UTC)
        deployed = sum(
            (position.cost_basis for position in self.positions.values()), Decimal(0)
        )
        reserved = self._reserved_for_orders()
        unrealized = sum(
            (position.unrealized_pnl for position in self.positions.values()),
            Decimal(0),
        )
        equity = self.cash + sum(
            (
                position.shares * position.mark_price
                for position in self.positions.values()
            ),
            Decimal(0),
        )
        deploy_limit = self._deploy_limit()
        reserve = self._reserve()
        return PaperAccount(
            updated_at=timestamp,
            starting_bankroll=self._settings.paper_bankroll,
            cash=self.cash,
            equity=equity,
            deploy_limit=deploy_limit,
            reserve=reserve,
            unallocated_cash=max(Decimal(0), equity - deploy_limit - reserve),
            deployed=deployed,
            reserved_for_orders=reserved,
            available_to_deploy=self._available_to_deploy(),
            realized_pnl=self.realized_pnl,
            unrealized_pnl=unrealized,
            high_water_realized_profit=self.high_water_realized_profit,
            open_positions=len(self.positions),
            open_orders=sum(
                order.status in {"OPEN", "PARTIAL"} for order in self.orders.values()
            ),
            wins=self.wins,
            losses=self.losses,
            signals_today=sum(
                signal.generated_at.date() == timestamp.date() and signal.allowed
                for signal in self.signals
            ),
            fills_today=self.fills_today,
            last_cycle_at=self.last_cycle_at,
            last_weather_at=self.last_weather_at,
            last_error=self.last_error,
        )

    def _available_to_deploy(self) -> Decimal:
        deployed = sum(
            (position.cost_basis for position in self.positions.values()), Decimal(0)
        )
        reserved = self._reserved_for_orders()
        return max(
            Decimal(0),
            min(
                self._deploy_limit() - deployed - reserved,
                self.cash - self._reserve() - reserved,
            ),
        )

    def _reserved_for_orders(self) -> Decimal:
        return sum(
            (
                self._reserved_cost(order)
                for order in self.orders.values()
                if order.side == "BUY" and order.status in {"OPEN", "PARTIAL"}
            ),
            Decimal(0),
        )

    def _daily_entry_count(self, now: datetime) -> int:
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        return sum(
            1
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and order.submitted_at.astimezone(timezone).date() == target_date
            and (
                order.status in {"OPEN", "PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        )

    def _entered_markets_today(self, now: datetime) -> set[str]:
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        return {
            order.market_id
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and order.submitted_at.astimezone(timezone).date() == target_date
            and (
                order.status in {"PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        }

    def _deploy_limit(self) -> Decimal:
        return (
            self._settings.paper_deploy_limit
            + self.high_water_realized_profit * self._settings.paper_profit_deploy_share
        )

    def _max_order_notional(self) -> Decimal:
        """Grow each paper ticket gradually from locked-in profits only."""

        return (
            self._settings.paper_max_order_notional
            + self.high_water_realized_profit * self._settings.paper_profit_order_share
        )

    def _reserve(self) -> Decimal:
        return (
            self._settings.paper_reserve
            + self.high_water_realized_profit
            * self._settings.paper_profit_reserve_share
        )

    def _reserved_cost(self, order: PaperOrder) -> Decimal:
        price = max(order.limit_price, order.max_entry_price)
        return order.remaining_shares * (price + self._taker_fee_per_share(price))

    def _exit_fee(self, shares: Decimal, price: Decimal) -> Decimal:
        return (
            shares * self._taker_fee_per_share(price)
            if self._settings.paper_charge_exit_taker_fee
            else Decimal(0)
        )

    @staticmethod
    def _exit_fee_per_share(price: Decimal) -> Decimal:
        return Decimal("0.05") * price * (Decimal(1) - price)

    @staticmethod
    def _taker_fee_per_share(price: Decimal) -> Decimal:
        """Weather-market taker fee: fee_rate * p * (1-p), per share."""
        return Decimal("0.05") * price * (Decimal(1) - price)

    @staticmethod
    def _paper_spec_complete(spec: ResolutionSpec) -> bool:
        return bool(
            spec.station_id
            and len(spec.station_id) == 4
            and spec.timezone
            and spec.local_date
            and spec.unit in {"C", "F"}
            and spec.rounding_method.value != "unknown"
        )

    @staticmethod
    def _maker_limit(book: LocalOrderBook, tick_size: Decimal) -> Decimal | None:
        bid, ask = book.best_bid, book.best_ask
        if bid is None:
            return (
                min(ask - tick_size, Decimal("0.96"))
                if ask is not None and ask > tick_size
                else None
            )
        if ask is None:
            return min(bid + tick_size, Decimal("0.96"))
        return min(bid + tick_size, ask - tick_size, Decimal("0.96"))

    @staticmethod
    def _id(*parts: str) -> str:
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]
