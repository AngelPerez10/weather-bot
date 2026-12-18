"""Capital, exposure caps, fees and price ceilings."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from zoneinfo import ZoneInfo

from weather_trader.market_data import LocalOrderBook
from weather_trader.market_data.fees import (
    LEGACY_WEATHER_TAKER_RATE,
    taker_fee_per_share,
    weather_taker_rate_at,
)
from weather_trader.paper.engine_parts.state import EngineState
from weather_trader.paper.models import (
    PaperAccount,
    PaperOrder,
    PaperPosition,
    PaperRiskSnapshot,
    PaperSignal,
)
from weather_trader.risk.temperature_exposure import TemperatureExposure, worst_temperature_loss
from weather_trader.signals.temperature_market import TemperatureQuestionParser


class SizingLayer(EngineState):
    """Capital, exposure caps, fees and price ceilings."""

    def account(self, now: datetime | None = None) -> PaperAccount:
        timestamp = now or datetime.now(UTC)
        deployed = sum((position.cost_basis for position in self.positions.values()), Decimal(0))
        reserved = self._reserved_for_orders()
        unrealized = sum(
            (position.unrealized_pnl for position in self.positions.values()),
            Decimal(0),
        )
        equity = self.cash + sum(
            (position.shares * position.mark_price for position in self.positions.values()),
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
            realized_pnl=self.realized_pnl - self.metrics_realized_baseline,
            unrealized_pnl=unrealized,
            high_water_realized_profit=self.high_water_realized_profit,
            open_positions=len(self.positions),
            open_orders=sum(order.status in {"OPEN", "PARTIAL"} for order in self.orders.values()),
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

    def risk_snapshot(self, now: datetime) -> PaperRiskSnapshot:
        """Charge remaining cost and fee-inclusive buys even across local midnight."""
        pnl = self._daily_realized_pnl(now)
        limit = self._settings.paper_bankroll * self._settings.paper_daily_loss_fraction
        opened = sum((p.cost_basis for p in self.positions.values()), Decimal(0))
        pending = self._reserved_for_orders()
        return PaperRiskSnapshot(
            enabled=self._settings.paper_limit_open_daily_risk, daily_limit=limit,
            per_order_limit=(
                limit / self._settings.paper_daily_risk_slots
                if self._settings.paper_limit_open_daily_risk else None
            ),
            minimum_notional=self._settings.paper_min_order_notional,
            realized_today=pnl, open_cost=opened, reserved_buys=pending,
            remaining=max(Decimal(0), limit + min(pnl, Decimal(0)) - opened - pending),
        )

    def _entry_headroom(self, now: datetime) -> Decimal:
        available = self._available_to_deploy()
        if self._settings.paper_limit_open_daily_risk:
            risk = self.risk_snapshot(now)
            return min(available, risk.remaining, risk.per_order_limit or risk.daily_limit)
        return available

    def _available_to_deploy(self) -> Decimal:
        deployed = sum((position.cost_basis for position in self.positions.values()), Decimal(0))
        reserved = self._reserved_for_orders()
        return max(
            Decimal(0),
            min(
                self._deploy_limit() - deployed - reserved,
                self.cash - self._reserve() - reserved,
            ),
        )

    def _reserved_for_orders(self) -> Decimal:
        # Only the handful of OPEN/PARTIAL orders contribute, but finding them
        # means walking every order ever created. `_available_to_deploy` calls
        # this once per candidate inside `_signal`, so the result is memoised
        # against the order book's own mutation counter -- any write to
        # `self.orders` bumps that counter and invalidates this by
        # construction (see _VersionedOrders).
        version = self.orders.version
        cached = self._reserved_for_orders_cache
        if cached is not None and cached[0] == version:
            return cached[1]
        reserved = sum(
            (
                self._reserved_cost(order)
                for order in self.orders.values()
                if order.side == "BUY" and order.status in {"OPEN", "PARTIAL"}
            ),
            Decimal(0),
        )
        self._reserved_for_orders_cache = (version, reserved)
        return reserved

    def _daily_entry_count(self, now: datetime) -> int:
        # Same shape as `_entered_markets_today`: one `astimezone()` per order
        # over the whole book, and that book never shrinks. Measured
        # 2026-09-11 on the live VPS profiler as one of the hottest frames on
        # an already-saturated core -- `_evaluate_entries` calls this (and
        # `_daily_value_entry_count` below) on every synchronized book
        # update, not once per cycle, so an unmemoised full scan over
        # thousands of historical orders repeats constantly. Memoised on the
        # same (order-book version, operator date) key as its siblings.
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        key = (self.orders.version, target_date)
        cached = self._daily_entry_count_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        count = sum(
            1
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and order.submitted_at.astimezone(timezone).date() == target_date
            and (
                order.status in {"OPEN", "PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        )
        self._daily_entry_count_cache = (key, count)
        return count

    def _daily_value_entry_count(self, now: datetime) -> int:
        """Count filled/open lower-priced entries for the operator's day.

        The submitted limit is the executable price actually risked. A maker
        order resting one tick below a 70–96c ask is therefore classified as a
        value entry too. Unfilled expired orders do not consume the quota.
        """

        # Same memoisation as `_daily_entry_count` above, same reason. The
        # value/ceiling settings are fixed for the process's lifetime, so the
        # (order-book version, date) key is still sufficient.
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        key = (self.orders.version, target_date)
        cached = self._daily_value_entry_count_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        value_floor = self._settings.paper_anomaly_entry_ceiling
        value_ceiling = self._settings.paper_fast_entry_floor
        count = sum(
            1
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and value_floor <= order.limit_price < value_ceiling
            and order.submitted_at.astimezone(timezone).date() == target_date
            and (
                order.status in {"OPEN", "PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        )
        self._daily_value_entry_count_cache = (key, count)
        return count

    def _daily_realized_pnl(self, now: datetime) -> Decimal:
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        target_date = now.astimezone(timezone).date()
        # Trades are frozen. Comparing references in a tuple avoids converting
        # the entire history to local time for each side of each market. A
        # replacement or a same-length history restoration also busts the cache.
        key = (target_date, self._settings.paper_trading_timezone, tuple(self.closed_trades))
        if self._daily_pnl_cache is not None and self._daily_pnl_cache[0] == key:
            return self._daily_pnl_cache[1]
        total = sum(
            (
                trade.pnl
                for trade in self.closed_trades
                if trade.closed_at.astimezone(timezone).date() == target_date
            ),
            Decimal(0),
        )
        self._daily_pnl_cache = key, total
        return total

    def _entered_markets_today(self, now: datetime) -> set[str]:
        # One `astimezone()` per order over the whole book: the profiler put
        # this among the top costs on a saturated core purely because the book
        # never shrinks. Memoised on the same order-book version counter as
        # `_reserved_for_orders`, plus the operator date it is asking about.
        #
        # Keyed on market_id alone (2026-11-23 review): each market is one
        # local day and its id is unique, so any filled entry still in the
        # book means "already traded". Filtering by the operator's calendar
        # day let a Tokyo market stopped out at 05:30Z be re-bought at 06:00Z
        # (midnight in Mexico City, still the same day in Tokyo).
        key = (self.orders.version,)
        cached = self._entered_markets_today_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        entered = {
            order.market_id
            for order in self.orders.values()
            if order.purpose == "ENTRY"
            and (
                order.status in {"PARTIAL", "FILLED"}
                or order.remaining_shares < order.original_shares
            )
        }
        self._entered_markets_today_cache = (key, entered)
        return entered

    def _deploy_limit(self) -> Decimal:
        # Scale from current locked-in P&L, not the historical peak. A loss
        # therefore reduces subsequent exposure instead of leaving the bot at
        # a stale high-water risk level.
        return max(
            Decimal(0),
            self._settings.paper_deploy_limit
            + self.realized_pnl * self._settings.paper_profit_deploy_share,
        )

    def _bankroll_scale(self) -> Decimal:
        """How far current locked-in P&L has grown -- or shrunk -- the base
        sizing, as a multiplier: 1.0 at breakeven, >1 after realized profit,
        <1 (down to the floor) after a realized loss.

        Applied to every per-order, per-lane and per-city notional cap so
        position sizing genuinely tracks the bank in both directions.
        Before this, `_max_order_notional` grew only from
        `max(realized_pnl, 0)` -- a ratchet that floors at the base cap and
        never gives it back, so a bank that shrank from losses kept sizing
        as if nothing happened. Mirrors `_deploy_limit`, which already scales
        the *total* deployable capital the same way; this extends the same
        idea to how big any *one* ticket is allowed to be. Floored well
        above zero so a drawdown cannot compound into a bank too small to
        ever size a trade large enough to recover from it.
        """

        base = self._settings.paper_max_order_notional
        grown = base + self.realized_pnl * self._settings.paper_profit_order_share
        return max(self._settings.paper_bankroll_scale_floor, grown / base)

    def _max_order_notional(self) -> Decimal:
        """Grow or shrink each paper ticket with locked-in P&L."""

        return self._settings.paper_max_order_notional * self._bankroll_scale()

    def sizing_ladder_multiplier(self) -> Decimal:
        return self._settings.paper_sizing_ladder_multiplier ** self.sizing_level

    def _probabilistic_cap(self, signal: PaperSignal) -> Decimal:
        """Forecast-lane cap: base (grown with profit) x confidence tier x ladder."""

        cap = self._lane_max_order_notional(
            self._settings.paper_probabilistic_entry_max_order_notional
        )
        if signal.model_probability >= self._settings.paper_probabilistic_high_confidence_probability:
            cap *= self._settings.paper_probabilistic_high_confidence_multiplier
        return cap * self.sizing_ladder_multiplier()

    def _record_ladder_outcome(self, pnl: Decimal) -> None:
        if pnl > 0:
            self.sizing_consecutive_wins += 1
            if self.sizing_consecutive_wins >= self._settings.paper_sizing_ladder_step_wins:
                self.sizing_consecutive_wins = 0
                self.sizing_level = min(
                    self._settings.paper_sizing_ladder_max_level, self.sizing_level + 1
                )
        elif pnl < 0:
            self.sizing_consecutive_wins = 0
            self.sizing_level = max(0, self.sizing_level - 1)

    def _lane_max_order_notional(self, base: Decimal) -> Decimal:
        """Scale a per-lane order cap at the same rate `_max_order_notional`

        scales the general one -- see `_bankroll_scale`. Found 2026-09-11:
        the per-lane caps (sealed_maker, hold_to_resolution,
        monotonic_single_source, and first_mover_single_source when
        separately configured) were plain `Decimal` settings, so raising
        them on 2026-09-10 ("apostar más") was a one-time bump that then sat
        frozen while realized profit kept growing the *general* cap right
        past them -- these lanes carry the highest-confidence signals
        (sealed/monotonic reads) yet were the ones stuck unable to size up
        with the bankroll. Same scale factor, just anchored to the lane's
        own base instead of the general one.
        """

        return base * self._bankroll_scale()

    def _min_edge_reference(self, signal: PaperSignal) -> Decimal:
        """The minimum net edge THIS signal's own lane required to authorize
        it at all -- the "at the floor" reference point for edge-scaled
        sizing.

        `net_edge` is shared between the general gate and the probabilistic
        one (same `SignalInput`, same formula -- only their `min_edge`
        differs), and `signal.probabilistic_entry` only records that the
        probabilistic lane's *confirmation* criteria (probability, ask
        floor, exact-bucket window) were met, not which gate's edge check
        actually admitted the trade -- a signal can clear the probabilistic
        lane's confirmation yet still get admitted through the general
        gate's looser edge minimum. Using the smaller of the two applicable
        minimums as the reference avoids treating a trade that only needed
        to clear the general gate's edge as if it were scraping by against
        the probabilistic lane's stricter 0.05 floor.
        """

        general_reference = self._min_edge_for(signal.model_probability)
        if not signal.probabilistic_entry:
            return general_reference
        if signal.model_probability < self._settings.paper_min_probability:
            # Below the general gate's own probability floor -- `decision`
            # (the general/high-confidence gate) structurally could not have
            # admitted this trade (its own model_probability check would
            # refuse it), so only the probabilistic gate's edge minimum ever
            # applied. This is the common case: the probabilistic lane's own
            # target population (paper_probabilistic_entry_min_probability,
            # 0.80 default) sits well below paper_min_probability (0.94), so
            # `min(general_reference, ...)` below was dead code for it --
            # general_reference (0.005-0.025) is always smaller than 0.05,
            # so it was silently substituting the wrong, far looser
            # reference for essentially every real probabilistic-lane trade,
            # sizing them at the full cap almost regardless of their actual
            # edge -- exactly the risky lane this feature most needed to
            # scale down when the edge was merely adequate.
            return self._settings.paper_probabilistic_entry_min_net_edge
        # High enough to structurally clear both gates' probability floors --
        # genuinely ambiguous which one admitted it, so use the smaller (more
        # generous) of the two as before.
        return min(general_reference, self._settings.paper_probabilistic_entry_min_net_edge)

    def _edge_scaled_budget_fraction(self, signal: PaperSignal) -> Decimal:
        """Personalize order size to how good THIS bet's own edge is, not
        just which lane it came from -- 2026-09-07, explicit user request.
        Before this, every signal in a lane sized to that lane's flat cap
        regardless of whether its net edge barely cleared the lane's own
        minimum or cleared it several times over.

        Linear interpolation only: a signal right at its lane's own minimum
        required edge sizes at `paper_edge_scaled_sizing_floor` (0.40
        default) of the lane's cap; a signal at 2x that minimum edge or more
        sizes at the full cap. Never below the floor, never above 1.0.
        Falls back to the full cap (1.0) when the reference edge is 0 or
        negative to avoid a division by zero -- that lane's own gate has
        already established a real minimum in every ordinary case.
        """

        # Sealed-maker, hold-to-resolution and ANY first-mover tier (both
        # single_source and two_source, not only single_source despite the
        # narrower name of the settings/cap this mirrors) price against true
        # settlement or a corroboration race, not the generic
        # fair_price-minus-ask `net_edge` this scales -- their sizing already
        # has its own, purpose-built cap and economics. Scaling them by a
        # `net_edge` figure that does not represent what actually admitted
        # them would corrupt tuned behaviour, not personalize it. Only the
        # general and probabilistic lanes -- where `net_edge` genuinely is
        # the admitting criterion -- are scaled.
        if (
            signal.sealed_maker_entry
            or signal.hold_to_resolution_entry
            or signal.single_source_monotonic_entry
            or signal.first_mover_tier != "none"
        ):
            return Decimal("1.00")
        floor = self._settings.paper_edge_scaled_sizing_floor
        reference = self._min_edge_reference(signal)
        if reference <= 0:
            return Decimal("1.00")
        excess_over_minimum = (signal.net_edge - reference) / reference
        fraction = floor + (Decimal("1.00") - floor) * excess_over_minimum
        return max(floor, min(Decimal("1.00"), fraction))

    def _reserve(self) -> Decimal:
        return (
            self._settings.paper_reserve
            + max(self.realized_pnl, Decimal(0)) * self._settings.paper_profit_reserve_share
        )

    def _reserved_cost(self, order: PaperOrder) -> Decimal:
        price = max(order.limit_price, order.max_entry_price)
        return order.remaining_shares * (price + taker_fee_per_share(price, self._order_fee_rate(order)))

    def _station_day_headroom(self, signal: PaperSignal) -> Decimal:
        fraction = self._settings.paper_station_day_loss_fraction
        if not fraction:
            return self._deploy_limit()
        parser = TemperatureQuestionParser()
        exposures: list[TemperatureExposure] = []
        for position in self.positions.values():
            if position.target_date == signal.target_date and (
                (signal.station_id and position.station_id == signal.station_id)
                or position.city == signal.city
            ):
                exposures.append(TemperatureExposure(
                    parser.parse(position.title), position.outcome, position.shares, position.cost_basis
                ))
        for order in self.orders.values():
            if (
                order.status in {"OPEN", "PARTIAL"} and order.purpose == "ENTRY"
                and order.target_date == signal.target_date
                and ((signal.station_id and order.station_id == signal.station_id) or order.city == signal.city)
            ):
                exposures.append(TemperatureExposure(
                    parser.parse(order.title), order.outcome, order.remaining_shares,
                    self._reserved_cost(order), pending=True,
                ))
        bankroll = max(Decimal(0), self._settings.paper_bankroll + self.realized_pnl)
        return max(Decimal(0), bankroll * fraction - worst_temperature_loss(exposures))

    @staticmethod
    def _order_fee_rate(order: PaperOrder) -> Decimal:
        return order.taker_fee_rate if order.taker_fee_rate is not None else weather_taker_rate_at(order.submitted_at)

    def _exit_fee(
        self, position: PaperPosition, shares: Decimal, price: Decimal, now: datetime
    ) -> Decimal:
        if not self._settings.paper_charge_exit_taker_fee:
            return Decimal(0)
        rate = position.taker_fee_rate
        return shares * taker_fee_per_share(price, rate if rate is not None else weather_taker_rate_at(now))

    def _min_edge_for(self, probability: Decimal) -> Decimal:
        """The `min_edge` `EntrySignalGate` will apply to this candidate.

        Mirrors the `gate = (...)` selection later in `cycle` -- kept as a
        single source so `_sealed_maker_ceiling` predicts the exact gate a
        signal will be judged against instead of a second, drifting copy.
        """

        return (
            self._settings.paper_high_confidence_min_net_edge
            if probability >= self._settings.paper_high_confidence_min_probability
            else self._settings.paper_min_edge
        )

    @staticmethod
    def _solve_price_below_cost_target(
        target: Decimal, fee_rate: Decimal = LEGACY_WEATHER_TAKER_RATE
    ) -> Decimal:
        """Highest `p` with `p + 0.05*p*(1-p) <= target` (the taker-fee curve).

        Solves the quadratic `0.05*p**2 - 1.05*p + target == 0` for its
        smaller root.
        """

        if fee_rate == 0:
            return min(max(target, Decimal(0)), Decimal("0.999"))
        a = fee_rate
        b = 1 + fee_rate
        discriminant = b * b - 4 * a * target
        if discriminant <= 0:
            return Decimal(0)
        price = (b - discriminant.sqrt()) / (2 * a)
        return min(max(price, Decimal(0)), Decimal("0.999"))

    def _sealed_maker_ceiling(
        self, probability: Decimal, min_edge: Decimal, fee_rate: Decimal = LEGACY_WEATHER_TAKER_RATE
    ) -> Decimal:
        """Highest sealed maker bid that still clears on both applicable gates.

        Computed live instead of the old flat 0.985 -- the point of making it
        dynamic is to let a bid climb past that constant and still win a
        queue whose resting best bid sits anywhere below true breakeven. Two
        independent constraints both have to hold, so the ceiling is the
        tighter of:
        (1) the round-trip against TRUE SETTLEMENT (not the 0.99 flip) stays
            above `paper_sealed_maker_min_net_edge` after the entry leg's
            taker fee. `reprice_and_exit`'s `immediate_bid_ready` already
            takes a 0.99 buyer opportunistically but otherwise holds a sealed
            position to real settlement at 1.00 (see `entered_on_seal`) --
            so 0.99 was never the actual floor this lane's economics should
            have been measured against, only a conservative stand-in for it.
            Settlement carries no CLOB taker fee (`_exit_fee_per_share(1)`
            evaluates to 0 by construction: `0.05*p*(1-p)` at p=1).
        (2) the model-probability net-edge gate this signal will actually be
            judged on (`EntrySignalGate`, `high_confidence` or plain
            depending on `probability`) still clears its own `min_edge`,
            after the same fixed adverse-selection/data-uncertainty
            penalties charged in `signal_input` below.
        Both reduce to the same `price + taker_fee(price) <= target` shape,
        so whichever `target` is smaller binds. Measured 2026-09-05: (2)
        dominates in practice regardless of how (1) is computed, because its
        fixed ~0.013 margin+cost haircut caps the ceiling near 0.986 even at
        probability=1 -- so this fix is a real correction (the round-trip
        floor is no longer artificially tighter than it should be) but not,
        by itself, what would let a bid compete with a resting 0.995-0.999.
        """

        settlement_value = Decimal(1)
        round_trip_target = (
            settlement_value
            - self._settings.paper_sealed_maker_min_net_edge
        )
        signal_gate_target = (
            probability
            - min_edge
            - self._SIGNAL_ADVERSE_SELECTION_PENALTY
            - self._SIGNAL_DATA_UNCERTAINTY_PENALTY
        )
        # A solved price that lands exactly on a gate's own boundary can come
        # back on the wrong side of it once the gate re-derives net_edge from
        # scratch (Decimal.sqrt() rounding vs. the gate's own arithmetic) --
        # so leave one tick of real headroom rather than a knife's edge.
        target = min(round_trip_target, signal_gate_target) - Decimal("0.0001")
        return self._solve_price_below_cost_target(target, fee_rate)

    def _maker_ceiling(
        self, sealed: bool, probability: Decimal, min_edge: Decimal,
        fee_rate: Decimal = LEGACY_WEATHER_TAKER_RATE,
    ) -> Decimal:
        """How high a resting bid may go.

        A sealed outcome is a physical fact, so what should cap the bid is
        the round-trip economics against the 0.99 exit and the entry gate's
        own net-edge requirement, computed live by `_sealed_maker_ceiling` --
        not a constant that sat one tick below where the opportunities are.
        """

        if sealed and self._settings.paper_sealed_maker_entry_enabled:
            return self._sealed_maker_ceiling(probability, min_edge, fee_rate)
        return self._settings.paper_reference_target_entry

    @staticmethod
    def _maker_limit(
        book: LocalOrderBook, tick_size: Decimal, ceiling: Decimal = Decimal("0.96")
    ) -> Decimal | None:
        """The price we would post, capped at `ceiling`.

        The cap used to be a hardcoded 0.96, one tick below where the reference
        trader is routinely filled. A sealed outcome passes the higher ceiling
        so the round-trip economics decide the price rather than a constant;
        every other caller keeps the old value.
        """

        # `ceiling` now comes from `_sealed_maker_ceiling`, which solves a
        # quadratic and so returns full Decimal precision (0.990951677...).
        # When it binds, that lands the limit between real tick levels: the
        # book has no such price, so `book.bids.get(limit)` in _entry_order
        # reads 0 queue-ahead and the fill model believes it is alone at the
        # front of a level that does not exist -- and a real CLOB would reject
        # the price outright. Snap down to the tick before comparing.
        ceiling = (
            (ceiling / tick_size).to_integral_value(rounding=ROUND_DOWN) * tick_size
            if tick_size > 0
            else ceiling
        )
        bid, ask = book.best_bid, book.best_ask
        if bid is None:
            return (
                min(ask - tick_size, ceiling)
                if ask is not None and ask > tick_size
                else None
            )
        if ask is None:
            return min(bid + tick_size, ceiling)
        return min(bid + tick_size, ask - tick_size, ceiling)
