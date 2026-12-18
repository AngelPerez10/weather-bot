from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import _candidate, _open_entry_order, _threshold_no_candidate

from weather_trader.config import Settings
from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.paper import (
    PaperTradingEngine,
)
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
)
from weather_trader.weather import EnsembleExtremeForecast


def test_maintenance_cycle_skips_duplicate_entry_evaluation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))

    _, signals = engine.cycle([candidate], now, evaluate_entries=False)

    assert signals == ()
    assert engine.account(now).open_orders == 0
    assert engine.account(now).open_positions == 0

    _, signals = engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    assert signals


def test_current_date_only_uses_market_city_timezone() -> None:
    # Mexico City is still on Aug 19 while Tokyo is already on Aug 20.
    now = datetime(2026, 8, 20, 1, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    tokyo_candidate = replace(
        candidate,
        spec=candidate.spec.model_copy(
            update={"timezone": "Asia/Tokyo", "local_date": date(2026, 8, 20)}
        ),
        extrema=replace(candidate.extrema, local_date=date(2026, 8, 20)),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0, paper_current_date_only=True))

    engine.cycle([tokyo_candidate], now)

    assert "target_date_not_today" not in engine.signals[-1].reasons


def test_current_date_only_rejects_tomorrow_in_market_city() -> None:
    now = datetime(2026, 8, 20, 1, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    mexico_tomorrow = replace(
        candidate,
        spec=candidate.spec.model_copy(
            update={
                "timezone": "America/Mexico_City",
                "local_date": date(2026, 8, 20),
            }
        ),
        extrema=replace(candidate.extrema, local_date=date(2026, 8, 20)),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0, paper_current_date_only=True))

    engine.cycle([mexico_tomorrow], now)

    assert "target_date_not_today" in engine.signals[-1].reasons


def test_cycle_returns_new_signals_after_audit_buffer_reaches_limit() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))
    _, first_signals = engine.cycle([_candidate(now, ".94", ".95")], now)
    assert len(first_signals) == 1
    engine.signals = [first_signals[0]] * 1000

    generated_at = now + timedelta(seconds=3)
    _, new_signals = engine.cycle(
        [_candidate(generated_at, ".94", ".95")],
        generated_at,
    )

    assert len(new_signals) == 1
    assert new_signals[0].generated_at == generated_at
    assert len(engine.signals) == 1000


def test_market_update_returns_new_signals_after_audit_buffer_reaches_limit() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))
    _, first_signals = engine.cycle([candidate], now)
    assert len(first_signals) == 1
    engine.signals = [first_signals[0]] * 1000

    generated_at = now + timedelta(seconds=3)
    refreshed = _candidate(generated_at, ".94", ".95")
    _, new_signals = engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        generated_at,
    )

    assert len(new_signals) == 1
    assert new_signals[0].generated_at == generated_at
    assert len(engine.signals) == 1000


def test_fast_round_trip_rejects_partial_entry_depth() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".90",
        bid_size="50",
        ask_size="4",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_fast_exit_liquidity=True,
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0
    assert engine.closed_trades == []


def test_reference_style_allows_cheap_price_gate_but_keeps_confidence_gate() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".79", ".81")
    represented = QuestionTemperatureRange(
        lower=Decimal(24), upper=Decimal(24), unit="C", kind="maximum"
    )
    candidate = replace(
        candidate,
        represented=represented,
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "entry_price_below_reference_style_floor" not in engine.signals[-1].reasons
    assert "high_confidence_confirmation_required" in engine.signals[-1].reasons
    assert "high_confidence_confirmation_required" in engine.signals[-1].reasons


def test_entry_requires_a_fresh_live_order_book() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    candidate.book.timestamp_ms = int((now - timedelta(seconds=5)).timestamp() * 1000)
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "entry_book_stale" in engine.signals[-1].reasons


def test_reference_style_rejects_unconfirmed_high_price_entry() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "high_confidence_confirmation_required" in engine.signals[-1].reasons


def test_reference_flash_entry_uses_direct_monotonic_breach() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(29), upper=Decimal(29), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(30)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(30)),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_require_fast_exit_liquidity=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.signals[-1].model_version == engine.model_version


def test_observation_strategy_uses_report_time_not_recent_fetch_time() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(29), upper=Decimal(29), unit="C", kind="maximum"
        ),
        extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(30),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=16),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_flash_entry=True,
            paper_weather_max_age_seconds=900,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert "weather_data_stale" in engine.signals[-1].reasons


def test_observation_strategy_rejects_a_different_station_than_market_rules() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")
    candidate = replace(
        candidate,
        extrema=replace(candidate.extrema, station_id="KJFK"),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_flash_entry=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert "market_station_mismatch" in engine.signals[-1].reasons


def test_value_lane_crosses_low_ask_only_after_monotonic_breach() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_monotonic_entry_floor=Decimal("0.70"),
            paper_fast_entry_floor=Decimal("0.97"),
            paper_max_value_open_markets=1,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.positions["market-1"].average_entry < Decimal("0.80")


def test_monotonic_value_entries_are_not_blocked_by_speculative_value_quota() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    first = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    second = replace(
        first,
        market=first.market.model_copy(
            update={"market_id": "market-value-2", "slug": "paris-value-2"}
        ),
        spec=first.spec.model_copy(update={"market_id": "market-value-2"}),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_monotonic_entry_floor=Decimal("0.70"),
            paper_fast_entry_floor=Decimal("0.97"),
            paper_max_open_markets=10,
            paper_max_value_open_markets=1,
        )
    )

    engine.cycle([first, second], now)

    assert engine.account(now).open_positions == 2


def test_anomaly_lane_rests_maker_bid_after_irreversible_breach() -> None:
    now = datetime(2026, 8, 16, 10, 51, 20, tzinfo=UTC)
    candidate = _candidate(now, ".56", ".99", bid_size="40", ask_size="40")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_anomaly_entry_floor=Decimal("0.50"),
            paper_anomaly_entry_ceiling=Decimal("0.70"),
        )
    )

    engine.cycle([candidate], now)

    orders = [order for order in engine.orders.values() if order.status == "OPEN"]
    assert len(orders) == 1
    assert orders[0].limit_price == Decimal("0.57")
    assert orders[0].aggressive_after is None
    assert engine.account(now).reserved_for_orders <= Decimal(12)
    assert engine.account(now).open_positions == 0

    fill_at = now + timedelta(seconds=1)
    engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        fill_at,
        [MarketTrade("no", Decimal("0.57"), Decimal(100), "SELL", fill_at)],
    )

    assert engine.account(fill_at).open_positions == 1
    assert engine.positions["market-1"].cost_basis <= Decimal(12)


def test_hourly_primary_feed_stays_confirmed_between_its_reports() -> None:
    """An hourly source keeps one report for an hour; polling it proves liveness.

    Freshness of the *reading* is still judged on latest_observed_at elsewhere,
    so this only stops a healthy poll loop from reading as a dead one.
    """

    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")
    base = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(29), upper=Decimal(29), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(30)),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_require_fast_exit_liquidity=False,
    )

    # Report first arrived 40 minutes ago and no newer one exists yet, but the
    # feed answered 5 seconds ago and still reports it.
    confirmed = replace(
        base,
        primary_extrema=replace(
            base.extrema,
            maximum_celsius=Decimal(30),
            latest_received_at=now - timedelta(minutes=40),
            latest_confirmed_at=now - timedelta(seconds=5),
        ),
    )
    engine = PaperTradingEngine(settings)
    engine.cycle([confirmed], now)
    assert "primary_source_confirmation_stale" not in engine.signals[-1].reasons

    # Same ageing report, but nothing has confirmed the feed since: still stale.
    unconfirmed = replace(
        base,
        primary_extrema=replace(
            base.extrema,
            maximum_celsius=Decimal(30),
            latest_received_at=now - timedelta(minutes=40),
            latest_confirmed_at=None,
        ),
    )
    engine = PaperTradingEngine(settings)
    engine.cycle([unconfirmed], now)
    assert "primary_source_confirmation_stale" in engine.signals[-1].reasons


def test_entry_above_98c_requires_a_probability_floor_above_the_price() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".985", ".99", bid_size="20", ask_size="20")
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
            paper_require_fast_exit_liquidity=False,
            paper_forecast_flash_entry=True,
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.model_probability < Decimal("0.999")
    assert "strict_price_requires_probability_0.999" in signal.reasons
    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0


def test_negative_value_signal_remains_blocked_after_reference_style_relaxation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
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
            member_maxima_celsius=(Decimal(26),) * 66 + (Decimal(24),) * 53,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_fast_exit_liquidity=False,
            paper_forecast_flash_entry=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0
    assert "non_positive_expected_value" in engine.signals[-1].reasons


def test_paper_engine_crosses_ask_after_short_maker_window() -> None:
    """The generic maker window (not the first-mover fast path) still waits.

    `_candidate` is first-mover tiered, so this pins
    `paper_first_mover_aggressive_after_seconds` back to the old universal
    default explicitly -- otherwise it would cross immediately (that is
    exactly what the immediate-cross default now does on purpose) and this
    test would no longer be exercising a maker window at all.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_first_mover_aggressive_after_seconds=5,
        )
    )
    engine.cycle([_candidate(now, ".95", ".97")], now)

    fill_time = now + timedelta(seconds=12)
    engine.cycle([_candidate(fill_time, ".95", ".97")], fill_time)

    assert engine.account(fill_time).open_positions == 1
    assert engine.account(fill_time).fills_today == 1
    position = engine.positions["market-1"]
    assert position.average_entry > Decimal("0.97")
    assert position.cost_basis <= Decimal(12)


def test_paper_engine_can_trade_monotonically_certain_yes_outcome() -> None:
    now = datetime(2026, 8, 8, 8, tzinfo=UTC)
    base = _candidate(now, ".94", ".96")
    yes_book = LocalOrderBook("yes")
    yes_book.apply(
        {
            "event_type": "book",
            "asset_id": "yes",
            "bids": [{"price": ".94", "size": "20"}],
            "asks": [{"price": ".96", "size": "20"}],
            "hash": "yes-book",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    candidate = replace(
        base,
        represented=QuestionTemperatureRange(
            lower=Decimal(22), upper=None, unit="C", kind="maximum"
        ),
        extrema=replace(base.extrema, maximum_celsius=Decimal(25)),
        token_id="yes",
        book=yes_book,
        outcome="Yes",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            # About the Yes-outcome path, not the first-mover immediate-cross
            # feature -- hold the order resting so it is still OPEN to check.
            paper_first_mover_aggressive_after_seconds=120,
        )
    )

    engine.cycle([candidate], now)

    open_orders = [order for order in engine.orders.values() if order.status == "OPEN"]
    assert len(open_orders) == 1
    assert open_orders[0].outcome == "Yes"


def test_structural_rejection_names_the_condition_that_failed() -> None:
    """A wide book must say so, not just report "not ready".

    ``rapid_exit_structural_ready`` folds nine independent book conditions into
    one boolean, so the aggregate reason cannot distinguish a merely stale book
    from one whose spread disqualifies it. Signals that already cleared every
    weather gate get stuck here, and without the specific condition there is no
    way to tell which limit to revisit.
    """

    now = datetime(2026, 8, 16, 10, 51, 20, tzinfo=UTC)
    # A 30c spread: far outside the 2c fast-exit limit, well inside every other
    # structural bound, so exactly one condition should be named.
    candidate = _candidate(now, ".60", ".90", bid_size="40", ask_size="40")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            # Off by default in code, on in the deployment this instruments.
            paper_require_rapid_exit_book=True,
            # The hold-to-resolution lane would waive the rapid-exit gate for
            # this sealed 0.90 entry; disable it so the structural diagnostic is
            # what is under test.
            paper_hold_to_resolution_enabled=False,
            # The general entry-spread gate rejects a wide book before the
            # structural gate runs, so it is widened here to isolate the one
            # condition under test.
            paper_max_entry_spread=Decimal("0.50"),
            paper_fast_exit_max_spread=Decimal("0.02"),
        )
    )

    engine.cycle([candidate], now)
    reasons = engine.signals[-1].reasons

    assert "rapid_exit_book_not_ready" in reasons
    assert "rapid_exit_structural_spread_too_wide" in reasons
    assert "rapid_exit_structural_book_stale" not in reasons
    assert "rapid_exit_structural_no_ask" not in reasons


def test_higher_24h_volume_wins_when_two_signals_compete_for_one_slot() -> None:
    """Liquid markets fill their exit fast; dead ones sit tying up capital.

    With two otherwise-identical monotonic entries and room for only one,
    the busier market must be the one that gets the slot -- that is the
    entire point of ranking by volume_24hr, not just a passive tiebreaker.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    quiet = _candidate(now, ".94", ".95")
    quiet = replace(
        quiet,
        market=quiet.market.model_copy(
            update={"volume_24hr": Decimal(5), "market_id": "market-quiet"}
        ),
        spec=quiet.spec.model_copy(update={"market_id": "market-quiet"}),
    )
    busy = replace(
        quiet,
        market=quiet.market.model_copy(
            update={"volume_24hr": Decimal(20_000), "market_id": "market-busy"}
        ),
        spec=quiet.spec.model_copy(update={"market_id": "market-busy"}),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_max_open_markets=10,
            paper_daily_entry_limit=1,
            # About the volume-ranking tiebreak, not the first-mover
            # immediate-cross feature -- hold the winning order resting so
            # it is still OPEN to check.
            paper_first_mover_aggressive_after_seconds=120,
        )
    )

    engine.cycle([quiet, busy], now)

    active_entries = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status == "OPEN"
    ]
    assert len(active_entries) == 1
    assert active_entries[0].market_id == "market-busy"


def test_entry_order_outlives_the_old_thirty_second_clock() -> None:
    """A passive bid is filled by whoever happens along, not on a schedule.

    At a 30s TTL the VPS expired 268 of 279 entry orders unfilled and opened 5
    positions in total. The order's real deadline is the freshness of the
    observation behind it, which `expires_at` already applies.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            # Hold the aggressive taker leg back so what is under test is the
            # bid resting, not the engine crossing the spread instead.
            # `_candidate` is first-mover tiered, so both knobs need pinning.
            paper_aggressive_after_seconds=120,
            paper_first_mover_aggressive_after_seconds=120,
            # This test is about the order surviving longer than a 30s clock,
            # not about how long a first-mover reservation should hold cash
            # (see paper_first_mover_order_ttl_seconds for that) -- pin it
            # back to a generous window so `later` is still inside it.
            paper_first_mover_order_ttl_seconds=120,
        )
    )
    engine.cycle([_candidate(now, ".94", ".95")], now)
    order = _open_entry_order(engine)

    later = now + timedelta(seconds=60)
    engine.cycle([_candidate(later, ".94", ".95")], later)

    assert engine.orders[order.order_id].status == "OPEN"


def test_expired_order_still_books_a_fill_that_printed_while_it_was_live() -> None:
    """The seller arrived while the bid was in the book, so the fill is real.

    Expiring first and discarding the trade batch dropped every fill that
    landed between two ticks -- a silent under-count that gets worse the
    longer orders rest. `_candidate` is first-mover tiered, so this now
    exercises `paper_first_mover_order_ttl_seconds` (30s default) rather
    than the general 300s -- the point under test (a fill that printed
    before expiry still counts, even if the batch arrives after) does not
    depend on which TTL produced that expiry.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0)
    )
    engine.cycle([_candidate(now, ".94", ".95")], now)
    order = _open_entry_order(engine)
    assert order.expires_at == now + timedelta(seconds=30)

    hit_at = now + timedelta(seconds=20)
    after_expiry = order.expires_at + timedelta(seconds=30)
    engine.cycle(
        [_candidate(after_expiry, ".94", ".95")],
        after_expiry,
        [MarketTrade("no", order.limit_price, Decimal(50), "SELL", hit_at)],
    )

    assert engine.orders[order.order_id].status == "FILLED"
    assert engine.account(after_expiry).open_positions == 1


def test_resting_entry_is_pulled_when_the_book_reprices_below_it() -> None:
    """An ask under our own bid makes any fill adverse by construction."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            # `_candidate` is first-mover tiered -- hold the aggressive taker
            # leg back so what is under test is the repricing-cancel path,
            # not the engine crossing the spread first, and outlive the
            # test's own `later` mark.
            paper_first_mover_aggressive_after_seconds=120,
            paper_first_mover_order_ttl_seconds=120,
        )
    )
    engine.cycle([_candidate(now, ".94", ".95")], now)
    order = _open_entry_order(engine)

    later = now + timedelta(seconds=60)
    collapsed = float(order.limit_price) - 0.15
    engine.cycle(
        [_candidate(later, f"{collapsed - 0.01:.2f}", f"{collapsed:.2f}")], later
    )

    pulled = engine.orders[order.order_id]
    assert pulled.status == "CANCELLED"
    assert pulled.cancel_reason == "entry_book_repriced_against_us"
    assert engine.account(later).open_positions == 0


def test_resting_entry_survives_a_book_that_only_drifts_within_the_margin() -> None:
    """One tick of slippage on a thin book is noise, not a re-pricing."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_entry_reprice_cancel_margin=Decimal("0.05"),
            paper_aggressive_after_seconds=120,
            paper_first_mover_aggressive_after_seconds=120,
            paper_first_mover_order_ttl_seconds=120,
        )
    )
    engine.cycle([_candidate(now, ".94", ".95")], now)
    order = _open_entry_order(engine)

    later = now + timedelta(seconds=60)
    drifted = float(order.limit_price) - 0.02
    engine.cycle([_candidate(later, f"{drifted - 0.01:.2f}", f"{drifted:.2f}")], later)

    assert engine.orders[order.order_id].status == "OPEN"


def test_resting_entry_is_pulled_when_the_station_reading_reverses() -> None:
    """The one thing that can falsify a monotonic entry is the station itself.

    Over a multi-minute rest a correction or a revised report has the time to
    arrive, which a 30-second order never had to survive.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            # About the reversal-cancel path, not how long a first-mover
            # reservation should hold cash -- outlive the test's `later` mark.
            paper_first_mover_order_ttl_seconds=120,
        )
    )
    engine.cycle([_candidate(now, ".94", ".95")], now)
    order = _open_entry_order(engine)
    assert order.monotonic_at_submit is True

    later = now + timedelta(seconds=60)
    # 25C put the "23C or below" question permanently out of reach; a revision
    # back to 20C puts it right back in play.
    revised = _candidate(later, ".94", ".95")
    corrected = replace(revised.extrema, maximum_celsius=Decimal(20))
    reversed_candidate = replace(revised, extrema=corrected, primary_extrema=corrected)
    engine.cycle([reversed_candidate], later)

    pulled = engine.orders[order.order_id]
    assert pulled.status == "CANCELLED"
    assert pulled.cancel_reason == "entry_observation_reversed"


def test_recent_history_veto_rounds_to_the_market_unit_and_spares_yes_bets() -> None:
    """A 32.6C day rounds to 33 the way settlement rounds, so it counts; and a
    Yes bet is never judged by the bin missing on other days."""

    now = datetime(2026, 8, 7, 16, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_recent_history_days=7,
    )
    week = ((date(2026, 8, 6), Decimal("32.6"), Decimal(26)),)
    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, week)], now)
    assert "recent_history_contradicts_forecast" in engine.signals[-1].reasons

    yes = replace(_threshold_no_candidate(now, week), token_id="yes", outcome="Yes")
    engine = PaperTradingEngine(settings)
    engine.cycle([yes], now)
    assert "recent_history_contradicts_forecast" not in engine.signals[-1].reasons


def test_a_station_still_reporting_on_another_feed_is_not_stale() -> None:
    """2026-11-23 review: routine-METAR markets judged freshness by the
    hourly routine row alone. ``freshness_observed_at`` (newest row of any
    feed) keeps the gate honest without moving the contract's value."""

    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")

    def with_age(freshness):
        extrema = replace(
            candidate.extrema,
            maximum_celsius=Decimal(30),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=16),
            freshness_observed_at=freshness,
        )
        engine = PaperTradingEngine(
            Settings(
                execution_mode="paper",
                paper_first_mover_primary_confirmation_seconds=0,
                paper_require_monotonic_confirmation=True,
                paper_monotonic_flash_entry=True,
                paper_weather_max_age_seconds=900,
            )
        )
        engine.cycle(
            [
                replace(
                    candidate,
                    represented=QuestionTemperatureRange(
                        lower=Decimal(29), upper=Decimal(29), unit="C", kind="maximum"
                    ),
                    extrema=extrema,
                    primary_extrema=extrema,
                )
            ],
            now,
        )
        return engine.signals[-1].reasons

    assert "weather_data_stale" in with_age(None)
    assert "weather_data_stale" not in with_age(now - timedelta(minutes=1))
