from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import (
    _bare_order,
    _candidate,
    _forecast_candidate,
    _forecast_exit_settings,
    _forecast_yes_candidate,
    _one_sided_candidate,
    _open_entry_order,
)

from weather_trader.config import Settings
from weather_trader.paper import (
    PaperTradingEngine,
)
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
)
from weather_trader.weather import EnsembleExtremeForecast


def test_two_secondary_sources_restore_normal_first_mover_sizing() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    noaa = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    twc = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=60),
        latest_received_at=now,
        latest_source="twc_currents_on_demand",
    )
    candidate = replace(
        candidate,
        extrema=noaa,
        secondary_extrema=(noaa, twc),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_primary_source_confirmation=True,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_flash_entry=True,
            paper_require_rapid_exit_book=True,
            paper_first_mover_secondary_enabled=True,
            paper_first_mover_single_source_enabled=True,
            paper_first_mover_max_observation_lag_seconds=900,
            paper_max_order_notional=Decimal(20),
            paper_quarantined_station_ids="",
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "two_source"
    assert signal.confirming_sources == (
        "noaa_aviation_weather",
        "twc_currents_on_demand",
    )
    # Two independent sources agreeing is stronger evidence than either one
    # alone, including a bare primary-only call -- gets the higher
    # multi-source-corroboration probability, not the older flat 0.999.
    assert signal.model_probability == Decimal("0.9995")
    assert engine.account(now).open_positions == 1
    assert Decimal(5) < engine.account(now).deployed <= Decimal(20)


def test_anomaly_lane_order_is_capped_by_its_own_notional_limit() -> None:
    now = datetime(2026, 8, 16, 10, 51, 20, tzinfo=UTC)
    candidate = _candidate(now, ".56", ".99", bid_size="40", ask_size="40")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_anomaly_entry_floor=Decimal("0.50"),
            paper_anomaly_entry_ceiling=Decimal("0.70"),
            # Generous general cap: only the anomaly-specific cap may bind here.
            paper_max_order_notional=Decimal(100),
            paper_anomaly_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    orders = [order for order in engine.orders.values() if order.status == "OPEN"]
    assert len(orders) == 1
    # Without the anomaly-specific cap this would size against the $100 general
    # cap, which grows further with realized profit.
    assert engine.account(now).reserved_for_orders <= Decimal(10)


def test_daily_entry_limit_counts_active_entry_orders() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    first = _candidate(now, ".94", ".95")
    second = replace(
        first,
        market=first.market.model_copy(
            update={"market_id": "market-2", "slug": "paris-23-below-2"}
        ),
        spec=first.spec.model_copy(update={"market_id": "market-2"}),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_max_open_markets=10,
            paper_daily_entry_limit=1,
            # This test is about the daily-entry-limit gate, not the
            # first-mover immediate-cross feature -- hold the resting order
            # resting so it is still there, as OPEN, to count.
            paper_first_mover_aggressive_after_seconds=120,
        )
    )

    engine.cycle([first, second], now)

    active_entries = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status == "OPEN"
    ]
    assert len(active_entries) == 1


def test_zero_daily_entry_limit_allows_multiple_active_entry_orders() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    first = _candidate(now, ".94", ".95")
    second = replace(
        first,
        market=first.market.model_copy(
            update={"market_id": "market-unlimited-2", "slug": "paris-unlimited-2"}
        ),
        spec=first.spec.model_copy(update={"market_id": "market-unlimited-2"}),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_max_open_markets=10,
            paper_daily_entry_limit=0,
            # This test is about the daily-entry-limit gate, not the
            # first-mover immediate-cross feature -- hold both resting orders
            # resting so they are still there, as OPEN, to count.
            paper_first_mover_aggressive_after_seconds=120,
        )
    )

    engine.cycle([first, second], now)

    active_entries = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status == "OPEN"
    ]
    assert len(active_entries) == 2


def test_profit_scales_full_deploy_limit_without_reserve() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))
    engine.cash = Decimal(310)
    engine.realized_pnl = Decimal(10)
    engine.high_water_realized_profit = Decimal(10)
    account = engine.account(now)
    assert account.deploy_limit == Decimal(160)
    assert account.reserve == Decimal(0)
    assert account.unallocated_cash == Decimal(150)
    assert engine._max_order_notional() == Decimal(13)


def test_realized_loss_shrinks_order_size_down_to_the_floor() -> None:
    """2026-09-21, user-reported: "que vaya subiendo o bajando lo que apuesta
    dependiendo del bank". Before this, `_max_order_notional` only ever grew
    from `max(realized_pnl, 0)` -- a realized loss left it sitting at the
    unchanged base cap, sizing every subsequent trade as if the bank had not
    shrunk at all. It must now shrink too, bounded by
    paper_bankroll_scale_floor so a drawdown cannot compound into a bank too
    small to ever size a trade large enough to recover from it.
    """

    settings = Settings(execution_mode="paper", paper_bankroll_scale_floor=Decimal("0.5"))
    engine = PaperTradingEngine(settings)

    # A large realized loss: profit_order_share (0.10) x -100 would drive the
    # raw ratio well under the floor, so the floor governs.
    engine.realized_pnl = Decimal(-100)
    assert engine._max_order_notional() == settings.paper_max_order_notional * Decimal("0.5")
    assert engine._lane_max_order_notional(Decimal(45)) == Decimal(45) * Decimal("0.5")

    # A small realized loss stays above the floor and shrinks proportionally
    # instead of clamping.
    engine.realized_pnl = Decimal(-6)
    # base 12 + (-6 * 0.10) = 11.4 -> scale 11.4/12 = 0.95
    expected = settings.paper_max_order_notional * Decimal("0.95")
    assert abs(engine._max_order_notional() - expected) < Decimal("0.0001")


def test_lane_specific_order_caps_grow_with_profit_same_as_the_general_cap() -> None:
    """2026-09-11: sealed_maker/hold_to_resolution/monotonic_single_source

    order caps were plain settings, frozen at whatever they were last set
    to (raised once, 2026-09-10, "apostar más") while realized profit kept
    growing only the *general* cap past them -- the highest-confidence
    lanes were the ones stuck unable to size up with the bankroll.

    2026-09-21: the growth rate itself became a multiplicative scale factor
    (`_bankroll_scale`, shared with `_max_order_notional`) instead of an
    additive one, so every lane's cap now shrinks in a realized drawdown too,
    not just grows from profit.
    """

    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    engine.realized_pnl = Decimal(100)

    # Default paper_max_order_notional is 12 and paper_profit_order_share is
    # 0.10 -- $100 profit grows the general cap to 12 + 10 = 22, an 11/6x
    # scale factor applied to every lane's own base the same way.
    expected = Decimal(45) * Decimal(22) / Decimal(12)
    assert abs(engine._lane_max_order_notional(Decimal(45)) - expected) < Decimal("0.0001")
    assert engine._lane_max_order_notional(Decimal(0)) == Decimal(0)


def test_probabilistic_lane_cap_grows_with_profit_too() -> None:
    """2026-09-13: the forecast lane (~95% of fills) was the last cap still
    frozen at its base while the bankroll grew."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".95", ".97", bid_size="200", ask_size="200")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
            paper_probabilistic_high_confidence_multiplier=Decimal(1),
        paper_probabilistic_entry_max_order_notional=Decimal(10),
        paper_max_order_notional=Decimal(100),
        paper_edge_scaled_sizing_floor=Decimal(1),
    )
    flat = PaperTradingEngine(settings)
    flat.cash = Decimal(1000)
    flat.cycle([candidate], now)
    grown = PaperTradingEngine(settings)
    grown.cash = Decimal(1000)
    grown.realized_pnl = Decimal(100)  # +$10 on the lane's $10 base
    grown.cycle([candidate], now)

    flat_notional = flat.positions["market-1"].cost_basis
    grown_notional = grown.positions["market-1"].cost_basis
    assert flat_notional <= Decimal(10) + Decimal("0.05")
    assert grown_notional > flat_notional
    assert grown_notional <= Decimal(20) + Decimal("0.05")


def test_realized_loss_reduces_dynamic_deploy_limit() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))
    engine.cash = Decimal(292)
    engine.realized_pnl = Decimal(-8)
    engine.high_water_realized_profit = Decimal(12)

    assert engine.account(now).deploy_limit == Decimal(142)


def test_probabilistic_entry_lane_enters_capped_when_enabled() -> None:
    """Enabling the lane admits the same candidate, sized to its own cap.

    The forecast confidence is real evidence, but not the sealed guarantee a
    monotonic entry has, so this must land at the dedicated probabilistic cap
    rather than the general per-order budget.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".95", ".97", bid_size="20", ask_size="20")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now - timedelta(minutes=58),
        ),
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_high_confidence_multiplier=Decimal(1),
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    position = engine.positions["market-1"]
    notional = position.shares * position.average_entry
    assert notional <= Decimal(10) + Decimal("0.01")
    assert engine.signals[-1].probabilistic_entry is True


def test_a_forecast_position_is_cut_at_the_drawdown_cap_even_while_the_ensemble_still_believes() -> None:
    """2026-09-14 strategy pivot: the forecast lane's losses are bounded by
    the price, because the ensemble is precisely what is wrong when such an
    entry goes bad (Chicago 86-87F read 99.7% right up to the 87.1F print,
    -100% of the stake). An 8c drawdown held past the confirmation window
    exits even though the forecast still supports the bet."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        _forecast_exit_settings(paper_probabilistic_entry_max_drawdown=Decimal("0.08"))
    )
    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1
    entry = engine.positions["market-1"].average_entry

    # Bid inside the band: nothing happens.
    later = now + timedelta(seconds=20)
    engine.cycle([_forecast_yes_candidate(later, ".92", ".93")], later)
    assert engine.account(later).open_positions == 1

    # Bid 0.86 (>8c under entry) held for 15s: cut, loss bounded near -10%.
    for offset in (40, 56):
        later = now + timedelta(seconds=offset)
        engine.cycle([_forecast_yes_candidate(later, ".86", ".87")], later)
    assert engine.account(later).open_positions == 0
    trade = engine.closed_trades[-1]
    assert trade.reason == "stop_loss_protective_exit"
    assert trade.exit_price == Decimal("0.86")
    assert entry - trade.exit_price >= Decimal("0.08")


def test_stale_single_secondary_source_caps_the_sealed_monotonic_lane() -> None:
    """The Houston KHOU case: one unconfirmed source, sealed but not fresh.

    Distinct from the fast first-mover single-source lane above (arrival age
    under paper_first_mover_max_arrival_age_seconds), this report is too old
    to race but still within the wider sealed-confirmation budget
    (paper_monotonic_confirmation_max_arrival_age_seconds). With no primary
    source and no second feed agreeing, this is exactly one station's word
    deciding the trade -- and that word was wrong for KHOU, so it must not
    get the unbounded general-purpose budget.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".14", ".15", bid_size="2000", ask_size="2000")
    # The primary (contractual) source is present, fresh, and does not itself
    # cross the strike -- exactly like KHOU's real Daily Observations table,
    # which never showed the low leaving 77F. Only one stale secondary
    # report claims otherwise.
    fresh_primary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(22),
        latest_observed_at=now,
        latest_received_at=now,
    )
    stale_crossing_secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now - timedelta(seconds=600),
        latest_source="noaa_aviation_weather",
    )
    candidate = replace(
        candidate,
        # The bot's own current-best reading matches the primary source; only
        # the secondary array carries the stale, anomalous report.
        extrema=fresh_primary,
        secondary_extrema=(stale_crossing_secondary,),
        primary_extrema=fresh_primary,
        # A real entry needs the probability/edge gates satisfied too; this
        # test isolates the sizing behaviour, so give it an unambiguous
        # forecast rather than weakening those unrelated gates.
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(30),) * 182,
            member_minima_celsius=(Decimal(10),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_primary_source_confirmation=True,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_first_mover_secondary_enabled=True,
        paper_first_mover_max_observation_lag_seconds=900,
        paper_monotonic_single_source_max_order_notional=Decimal(10),
        paper_quarantined_station_ids="",
    )
    engine = PaperTradingEngine(settings)

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.single_source_monotonic_entry is True
    assert engine.account(now).open_positions == 1
    assert engine.account(now).deployed <= Decimal(10) + Decimal("0.01")


def test_probabilistic_entries_are_paced_not_bursted_from_one_forecast_batch() -> None:
    """The Aug 30 shape: 7 cities, one forecast refresh, one instant.

    The ensemble refreshes every station in a single batch, so multiple
    candidates can become eligible in the exact same reactor cycle sharing
    the identical probability value. Only one probabilistic entry may land
    per cooldown window; the rest must wait for a later cycle.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidates = [
        _forecast_candidate(now, "market-a", "AAAA"),
        _forecast_candidate(now, "market-b", "BBBB"),
        _forecast_candidate(now, "market-c", "CCCC"),
    ]
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_max_order_notional=Decimal(10),
            paper_probabilistic_entry_min_interval_seconds=90,
        )
    )

    engine.cycle(candidates, now)

    assert engine.account(now).open_positions == 1

    # Once the cooldown has actually elapsed, the next signal is free to land.
    # A fresh book per candidate matters here -- reusing the first cycle's
    # book would read as stale/desynchronized at the later timestamp and
    # mask the cooldown behaviour behind an unrelated rejection.
    later = now + timedelta(seconds=91)
    still_pending = [
        _forecast_candidate(later, "market-b", "BBBB"),
        _forecast_candidate(later, "market-c", "CCCC"),
    ]
    engine.cycle(still_pending, later)

    assert engine.account(later).open_positions == 2


def test_sealed_maker_bid_may_exceed_the_old_hardcoded_096_cap() -> None:
    """0.96 sat one tick below where these fills actually happen."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.97")], now)

    assert _open_entry_order(engine).limit_price == Decimal("0.98")


def test_reserved_capital_is_recomputed_whenever_the_order_book_changes() -> None:
    """`_reserved_for_orders` is memoised against the order book's version.

    It is reached once per candidate through `_available_to_deploy` inside
    `_signal`, so it is cached -- but a stale value would let the engine
    believe capital is free when it is still committed. Any write to
    `engine.orders` must invalidate it.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )
    engine.cycle([_one_sided_candidate(now, "0.96")], now)
    order = _open_entry_order(engine)

    assert engine._reserved_for_orders() > Decimal(0)

    engine.orders[order.order_id] = order.model_copy(update={"status": "EXPIRED"})

    assert engine._reserved_for_orders() == Decimal(0)


def test_sealed_maker_ceiling_wins_a_queue_the_old_flat_cap_would_lose() -> None:
    """2026-09-04: 8 resting bids capped at the flat 0.985 sat BEHIND other
    bidders already resting just above it, so they never reached the front
    of the queue and expired `maker_ttl_expired` on repeat. A best bid still
    inside the real round-trip breakeven should be matchable/beatable rather
    than refused outright by a flat constant.

    The margin is genuinely thin here -- the entry gate's own net-edge floor
    (`paper_high_confidence_min_net_edge` + the fixed adverse-selection/
    data-uncertainty penalties) binds before the round-trip-vs-exit economics
    do, so the dynamic ceiling only clears the old 0.985 by a few hundredths
    of a cent at a realistic ~0.999 monotonic probability -- not enough to
    reach the 0.995-0.999 range other bidders were actually resting at on
    2026-09-04. That gap is a separate, deliberate risk/margin setting, not a
    ceiling-formula bug.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.9848")], now)

    order = _open_entry_order(engine)
    assert order.limit_price > Decimal("0.9848")  # jumps ahead of the resting bid
    assert order.limit_price > Decimal("0.985")  # past the old flat cap


def test_sealed_maker_lane_is_bounded_by_its_own_notional_cap() -> None:
    """A lane that waives the fast-exit book gate must not size like the rest."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)

    def notional(cap: Decimal) -> Decimal:
        engine = PaperTradingEngine(
            Settings(
                execution_mode="paper",
                paper_first_mover_primary_confirmation_seconds=0,
                # Bankroll well above the cap, so what binds is the lane and
                # not the general per-order limit.
                paper_bankroll=Decimal(5000),
                paper_require_rapid_exit_book=True,
                paper_sealed_maker_max_order_notional=cap,
            )
        )
        engine.cycle([_one_sided_candidate(now, "0.96")], now)
        order = _open_entry_order(engine)
        return order.original_shares * order.limit_price

    # The natural size here is ~11.8 (the general per-order limit). A lane cap
    # of 11 has to bind below that; 25 must leave it alone.
    capped = notional(Decimal(11))
    uncapped = notional(Decimal(25))
    assert capped <= Decimal(11)
    assert capped < uncapped


def test_edge_scaled_sizing_interpolates_between_floor_and_full_cap() -> None:
    """2026-09-07, explicit user request: personalize order size to how good
    THIS bet's own edge is, not just which lane it came from. A signal right
    at its lane's own minimum required edge sizes at the configured floor
    (0.40 default); a signal at 2x that minimum or more sizes at the full
    cap; in between, it is a straight line.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(27), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )
    engine.cycle([candidate], now)
    base_signal = engine.signals[-1]
    assert not base_signal.hold_to_resolution_entry
    assert not base_signal.sealed_maker_entry
    reference = engine._min_edge_reference(base_signal)

    at_floor = base_signal.model_copy(update={"net_edge": reference})
    assert engine._edge_scaled_budget_fraction(at_floor) == Decimal("0.40")

    at_double = base_signal.model_copy(update={"net_edge": reference * 2})
    assert engine._edge_scaled_budget_fraction(at_double) == Decimal("1.00")

    at_150_percent = base_signal.model_copy(update={"net_edge": reference * Decimal("1.5")})
    assert engine._edge_scaled_budget_fraction(at_150_percent) == Decimal("0.70")

    # Never rewarded for an edge below the lane's own minimum -- clamped to
    # the floor, not extrapolated below it.
    below_floor = base_signal.model_copy(update={"net_edge": reference / 2})
    assert engine._edge_scaled_budget_fraction(below_floor) == Decimal("0.40")

    # Never scaled beyond the full cap for an outsized edge.
    way_above = base_signal.model_copy(update={"net_edge": reference * 10})
    assert engine._edge_scaled_budget_fraction(way_above) == Decimal("1.00")


def test_edge_scaled_sizing_skips_settlement_priced_lanes() -> None:
    """Sealed-maker, hold-to-resolution and first-mover entries price
    against true settlement or a corroboration race, not the generic
    fair_price-minus-ask edge this scales -- they always size at the full
    (their own, separately-capped) budget regardless of net_edge.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0)
    )
    candidate = _candidate(now, ".80", ".82")
    engine.cycle([candidate], now)
    weak_edge_signal = engine.signals[-1].model_copy(
        update={"net_edge": Decimal("0.0001"), "sealed_maker_entry": True}
    )
    assert engine._edge_scaled_budget_fraction(weak_edge_signal) == Decimal("1.00")


def test_fresh_day_primary_only_seal_caps_the_sealed_monotonic_lane() -> None:
    """Milan 2026-09-09 (`4321887`, "24C exactly" No): a monotonic seal
    asserted by the PRIMARY source alone, in the first hour after local
    midnight, with no secondary corroboration and no track record yet that
    day, sized to $20.48 -- more than double the $10 cap -- because a
    primary-confirmed seal is normally trusted uncapped. That is right once
    the day is established, but not in its first hour with zero
    corroboration: a transient day-boundary artifact in the upstream feed's
    own "recent window" query is uniquely possible right then. This mirrors
    the Houston KHOU shape (one uncorroborated source, full-size exposure to
    whatever it got wrong) just on the primary side instead of the
    secondary side.
    """

    now = datetime(2026, 8, 6, 22, tzinfo=UTC)  # 00:00 in Paris on Aug 7
    candidate = _candidate(now, ".94", ".96", bid_size="2000", ask_size="2000")
    fresh_day_primary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now,
        latest_received_at=now,
    )
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(24), upper=Decimal(24), unit="C", kind="maximum"
        ),
        extrema=fresh_day_primary,
        primary_extrema=fresh_day_primary,
        secondary_extrema=(),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(30),) * 182,
            member_minima_celsius=(Decimal(10),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_primary_source_confirmation=True,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_monotonic_single_source_max_order_notional=Decimal(10),
        paper_quarantined_station_ids="",
    )
    engine = PaperTradingEngine(settings)

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.single_source_monotonic_entry is True
    assert engine.account(now).open_positions == 1
    assert engine.account(now).deployed <= Decimal(10) + Decimal("0.01")


def test_established_day_primary_only_seal_is_not_capped() -> None:
    """The new fresh-day cap above must not widen to primary-confirmed
    entries generally: the same seal, hours into an established day instead
    of its first hour, keeps the full general-purpose budget.
    """

    now = datetime(2026, 8, 7, 12, tzinfo=UTC)  # 14:00 in Paris
    candidate = _candidate(now, ".94", ".96", bid_size="2000", ask_size="2000")
    established_day_primary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now,
        latest_received_at=now,
    )
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(24), upper=Decimal(24), unit="C", kind="maximum"
        ),
        extrema=established_day_primary,
        primary_extrema=established_day_primary,
        secondary_extrema=(),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(30),) * 182,
            member_minima_celsius=(Decimal(10),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_primary_source_confirmation=True,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_monotonic_single_source_max_order_notional=Decimal(10),
        paper_max_order_notional=Decimal(20),
        paper_quarantined_station_ids="",
    )
    engine = PaperTradingEngine(settings)

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.single_source_monotonic_entry is False
    assert engine.account(now).open_positions == 1
    assert engine.account(now).deployed > Decimal(10)


def test_min_edge_reference_uses_probabilistic_floor_for_the_lanes_own_population() -> None:
    """2026-09-09 code-review finding: `min(general_reference, 0.05)` was
    dead code for the probabilistic lane's own real population -- a signal
    below the general gate's own probability floor (0.94) structurally
    cannot have been admitted by it, so only the probabilistic gate's 0.05
    edge minimum ever applied, but general_reference (0.005-0.025) is always
    smaller than 0.05, so `min()` silently substituted the wrong, far looser
    reference for essentially every real probabilistic-lane trade.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0)
    )
    candidate = _candidate(now, ".80", ".82")
    engine.cycle([candidate], now)
    base_signal = engine.signals[-1]

    below_general_floor = base_signal.model_copy(
        update={"probabilistic_entry": True, "model_probability": Decimal("0.85")}
    )
    assert below_general_floor.model_probability < engine._settings.paper_min_probability
    assert engine._min_edge_reference(
        below_general_floor
    ) == engine._settings.paper_probabilistic_entry_min_net_edge

    # Above both floors: genuinely ambiguous which gate admitted it, so the
    # smaller (more generous) of the two applies, as before.
    above_general_floor = base_signal.model_copy(
        update={"probabilistic_entry": True, "model_probability": Decimal("0.995")}
    )
    assert engine._min_edge_reference(above_general_floor) == min(
        engine._min_edge_for(Decimal("0.995")),
        engine._settings.paper_probabilistic_entry_min_net_edge,
    )


def test_edge_scaled_budget_never_drops_below_the_exchange_minimum_notional() -> None:
    """2026-09-09 code-review finding: scaling a general-lane signal down by
    edge could shrink the budget below paper_min_order_notional (the dollar
    floor `_entry_order` actually enforces) even though it stayed above
    `min_order_size` in shares -- `allowed=True` on the signal, yet zero
    shares actually trade because the immediate-entry path's own minimum-
    notional check silently rejects it.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_min_order_notional=Decimal(10),
        paper_max_order_notional=Decimal(12),
        paper_edge_scaled_sizing_floor=Decimal("0.40"),
    )
    engine = PaperTradingEngine(settings)
    candidate = _candidate(now, ".80", ".82")
    engine.cycle([candidate], now)
    base_signal = engine.signals[-1]
    assert not base_signal.probabilistic_entry

    # A weak-but-authorized edge right at the lane's own minimum would scale
    # a $12 cap to $4.80 (0.40 floor) without the fix -- well under the $10
    # exchange notional minimum, silently erasing an otherwise-authorized
    # trade. Forces the general-lane shape explicitly (this candidate is
    # otherwise a sealed/contractual entry, exempt from edge-scaling on
    # purpose) to isolate the min-notional floor being tested.
    reference = engine._min_edge_reference(base_signal)
    weak_edge_signal = base_signal.model_copy(
        update={
            "allowed": True,
            "net_edge": reference,
            "reasons": (),
            "hold_to_resolution_entry": False,
            "sealed_maker_entry": False,
            "first_mover_tier": "none",
        }
    )
    fraction = engine._edge_scaled_budget_fraction(weak_edge_signal)
    assert fraction == Decimal("0.40")

    order = engine._entry_order(candidate, weak_edge_signal, now)
    assert order is not None
    # A resting order sizes shares against the conservative worst-case
    # all-in price (paper_max_entry_price + fee), not its own (cheaper)
    # limit_price -- mirror that here to check the actual invariant that
    # matters: the exchange's minimum-notional check downstream uses this
    # same multiplication.
    sizing_price = settings.paper_max_entry_price
    from weather_trader.market_data.fees import taker_fee_per_share, weather_taker_rate_at

    worst_case_all_in = sizing_price + taker_fee_per_share(sizing_price, weather_taker_rate_at(now))
    # Allow the same 0.0001-share ROUND_DOWN quantization the code itself
    # applies -- the floored budget was ~$10, not the ~$4.80 the bug would
    # have produced (shares would round down to ~4.87, not ~10.14).
    assert order.original_shares * worst_case_all_in >= Decimal("9.99")


def test_preemption_cancels_the_weakest_order_for_a_much_better_signal() -> None:
    """2026-09-12, explicit user request: capital was landing on whichever

    signal arrived first, not the best one. A signal that clears the
    minimum-score margin over the weakest eligible resting order bumps it.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    old_enough = now - timedelta(seconds=10)
    engine.orders["weak"] = _bare_order(
        order_id="weak", submitted_at=old_enough, reference_score=Decimal("0.10")
    )
    engine.orders["strong"] = _bare_order(
        order_id="strong", submitted_at=old_enough, reference_score=Decimal("0.50")
    )

    engine._preempt_for_better_signal(Decimal("0.25"), now)

    assert engine.orders["weak"].status == "CANCELLED"
    assert engine.orders["weak"].cancel_reason == "preempted_by_better_signal"
    assert engine.orders["strong"].status == "OPEN"


def test_preemption_never_touches_first_mover_orders() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    old_enough = now - timedelta(seconds=10)
    engine.orders["fm"] = _bare_order(
        order_id="fm",
        submitted_at=old_enough,
        reference_score=Decimal("0.10"),
        first_mover_tier="single_source",
    )

    engine._preempt_for_better_signal(Decimal("0.90"), now)

    assert engine.orders["fm"].status == "OPEN"


def test_preemption_protects_a_brand_new_order() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    engine.orders["fresh"] = _bare_order(
        order_id="fresh", submitted_at=now, reference_score=Decimal("0.10")
    )

    engine._preempt_for_better_signal(Decimal("0.90"), now)

    assert engine.orders["fresh"].status == "OPEN"


def test_preemption_requires_a_real_margin_not_a_coin_flip() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    old_enough = now - timedelta(seconds=10)
    engine.orders["resting"] = _bare_order(
        order_id="resting", submitted_at=old_enough, reference_score=Decimal("0.40")
    )

    # Only marginally better -- below the default 0.10 margin.
    engine._preempt_for_better_signal(Decimal("0.45"), now)

    assert engine.orders["resting"].status == "OPEN"


def test_preemption_is_rate_limited() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    old_enough = now - timedelta(seconds=10)
    engine.orders["first_weak"] = _bare_order(
        order_id="first_weak", submitted_at=old_enough, reference_score=Decimal("0.10")
    )
    engine.orders["second_weak"] = _bare_order(
        order_id="second_weak", submitted_at=old_enough, reference_score=Decimal("0.10")
    )

    engine._preempt_for_better_signal(Decimal("0.90"), now)
    assert engine.orders["first_weak"].status == "CANCELLED"

    soon_after = now + timedelta(seconds=1)
    engine._preempt_for_better_signal(Decimal("0.90"), soon_after)
    assert engine.orders["second_weak"].status == "OPEN"


def test_prune_drops_old_terminal_orders_but_keeps_recent_and_open_ones() -> None:
    """2026-09-12, explicit user request: the orders dict never shrank on its

    own, and today's own faster TTLs (300s -> 30s) made it pile up roughly
    10x faster, dominating cycle time. Only old, resolved orders go.
    """

    now = datetime(2026, 9, 12, 12, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    old = now - timedelta(hours=200)
    recent = now - timedelta(hours=1)
    engine.orders["old_filled"] = _bare_order(
        order_id="old_filled", submitted_at=old, reference_score=Decimal(0), status="FILLED"
    )
    engine.orders["old_expired"] = _bare_order(
        order_id="old_expired", submitted_at=old, reference_score=Decimal(0), status="EXPIRED"
    )
    engine.orders["old_open"] = _bare_order(
        order_id="old_open", submitted_at=old, reference_score=Decimal(0), status="OPEN"
    )
    engine.orders["recent_cancelled"] = _bare_order(
        order_id="recent_cancelled",
        submitted_at=recent,
        reference_score=Decimal(0),
        status="CANCELLED",
    )

    removed = engine._prune_terminal_orders(now)

    assert removed == 2
    assert "old_filled" not in engine.orders
    assert "old_expired" not in engine.orders
    # Still open, no matter how old -- never pruned.
    assert "old_open" in engine.orders
    # Terminal but inside the retention window -- kept.
    assert "recent_cancelled" in engine.orders


def test_prune_is_rate_limited() -> None:
    now = datetime(2026, 9, 12, 12, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    old = now - timedelta(hours=200)
    engine.orders["old_filled"] = _bare_order(
        order_id="old_filled", submitted_at=old, reference_score=Decimal(0), status="FILLED"
    )

    assert engine._prune_terminal_orders(now) == 1

    old2 = now - timedelta(hours=200)
    engine.orders["old_filled_2"] = _bare_order(
        order_id="old_filled_2", submitted_at=old2, reference_score=Decimal(0), status="FILLED"
    )
    soon_after = now + timedelta(seconds=5)
    # Within paper_order_prune_seconds (default 300s) of the last sweep --
    # does nothing yet, even though a stale order exists.
    assert engine._prune_terminal_orders(soon_after) == 0
    assert "old_filled_2" in engine.orders


def test_high_confidence_forecast_entries_size_double_and_the_ladder_climbs_and_falls() -> None:
    """2026-09-15 (user): >=99% forecast entries size 2x; 25 straight wins lift
    every forecast-lane cap x1.5, one loss drops a level and resets the streak."""

    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_probabilistic_entry_max_order_notional=Decimal(5),
            paper_sizing_ladder_step_wins=3,
        )
    )
    now = datetime(2026, 9, 15, 20, tzinfo=UTC)
    sig = engine.signals  # unused; build signals directly
    from weather_trader.paper import PaperSignal

    def signal(p: str) -> PaperSignal:
        return PaperSignal(
            signal_id="s", market_id="m", token_id="t", title="t", city="c", target_date=date(2026, 9, 15),
            outcome="No", generated_at=now, model_probability=Decimal(p), ask_price=Decimal("0.95"),
            fair_price=Decimal(p), net_edge=Decimal("0.03"), expected_value=Decimal("0.03"),
            weather_age_seconds=60, observed_extreme=Decimal(20), observed_unit="C", model_version="v",
            allowed=True, reasons=(), probabilistic_entry=True,
        )

    assert engine._probabilistic_cap(signal("0.985")) == Decimal(5)
    assert engine._probabilistic_cap(signal("0.995")) == Decimal(10)

    for _ in range(3):
        engine._record_ladder_outcome(Decimal("0.2"))
    assert engine.sizing_level == 1 and engine.sizing_consecutive_wins == 0
    assert engine._probabilistic_cap(signal("0.985")) == Decimal("7.5")
    assert engine._probabilistic_cap(signal("0.995")) == Decimal(15)

    engine._record_ladder_outcome(Decimal("0.2"))
    engine._record_ladder_outcome(Decimal("-1"))
    assert engine.sizing_level == 0 and engine.sizing_consecutive_wins == 0
    assert engine._probabilistic_cap(signal("0.985")) == Decimal(5)


def test_settlement_taker_survives_the_behind_best_bid_rule_and_is_capped() -> None:
    """2026-09-15: the maker-behind-best-bid rule zeroed sealed_maker_quote and
    took the 0.99->1.00 settlement taker down with it. A sealed outcome with a
    real ask at/under the settlement ceiling is a taker opportunity, not a
    resting bid; it sizes to its own $20 cap, not the $45 sealed cap."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            paper_maker_bid_skip_when_behind_best_bid=True,
            paper_sealed_maker_max_order_notional=Decimal(45),
            paper_sealed_settlement_max_order_notional=Decimal(20),
        )
    )
    # Crowd bid 0.995 (our maker bid would sit behind it) AND a 0.99 ask.
    engine.cycle([_candidate(now, "0.995", "0.99", ask_size="200")], now)
    signal = engine.signals[-1]
    assert "maker_bid_too_far_behind_best_bid" not in signal.reasons
    assert engine.account(now).open_positions == 1
    position = engine.positions["market-1"]
    assert position.average_entry >= Decimal("0.99")
    assert position.cost_basis <= Decimal(20) + Decimal("0.05")
