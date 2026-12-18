from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import _candidate, _open_entry_order

from weather_trader.config import Settings
from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.paper import (
    PaperTradingEngine,
)


def test_passive_burst_warmup_does_not_open_bootstrap_position() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".95", ".96", bid_size="100", ask_size="100")
    candidate.book.asks[Decimal("0.99")] = Decimal(500)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_require_rapid_exit_book=True,
            paper_first_mover_enabled=False,
            paper_require_passive_burst=True,
        )
    )

    _, signals = engine.cycle([candidate], now)

    assert signals[-1].allowed is False
    assert "passive_burst_samples_insufficient" in signals[-1].reasons
    assert engine.account(now).deployed == 0
    # A static book with no ask discount, 0.99 flow, shrinking queue or sibling
    # move is not an actionable burst sample and must not pollute the model.
    assert engine.analytics.metrics()["passive_active_trials"] == 0


def test_passive_burst_gate_authorizes_learned_multimarket_burst() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_passive_burst=True,
        paper_passive_burst_min_samples=20,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_first_mover_enabled=False,
    )
    engine = PaperTradingEngine(settings)
    context = "w1-d1-b1-q1-s1"
    for index in range(20):
        token_id = f"passive-training-{index}"
        engine.analytics.observe_passive_candidate(
            token_id=token_id,
            city="Paris",
            station_id="LFPB",
            entry_price=Decimal("0.96"),
            exit_bid_depth=Decimal(0),
            minimum_exit_shares=Decimal(5),
            observed_at=now - timedelta(minutes=2),
            context_key=context,
        )
        engine.analytics.observe_passive_candidate(
            token_id=token_id,
            city="Paris",
            station_id="LFPB",
            entry_price=Decimal("0.99"),
            exit_bid_depth=Decimal(10),
            minimum_exit_shares=Decimal(5),
            observed_at=now - timedelta(minutes=2) + timedelta(seconds=4),
            context_key=context,
        )

    initial = _candidate(now, ".97", ".98", bid_size="100", ask_size="100")
    initial.book.asks[Decimal("0.99")] = Decimal(20)
    initial_extrema = replace(initial.extrema, latest_observed_at=now)
    initial = replace(initial, extrema=initial_extrema, primary_extrema=initial_extrema)
    sibling_book = LocalOrderBook("no-sibling")
    sibling_book.apply(
        {
            "event_type": "book",
            "asset_id": "no-sibling",
            "bids": [{"price": ".94", "size": "100"}],
            "asks": [{"price": ".95", "size": "100"}],
            "hash": "sibling-initial",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    sibling = replace(
        initial,
        market=initial.market.model_copy(
            update={"market_id": "market-sibling", "slug": "paris-sibling"}
        ),
        spec=initial.spec.model_copy(update={"market_id": "market-sibling"}),
        token_id="no-sibling",
        book=sibling_book,
    )
    engine.market_update([sibling, initial], {"no-sibling": sibling_book, "no": initial.book}, now)

    burst_at = now + timedelta(seconds=6)
    current = _candidate(burst_at, ".95", ".96", bid_size="100", ask_size="100")
    current.book.asks[Decimal("0.99")] = Decimal(10)
    current_extrema = replace(current.extrema, latest_observed_at=burst_at)
    current = replace(current, extrema=current_extrema, primary_extrema=current_extrema)
    sibling_burst_book = LocalOrderBook("no-sibling")
    sibling_burst_book.apply(
        {
            "event_type": "book",
            "asset_id": "no-sibling",
            "bids": [{"price": ".96", "size": "100"}],
            "asks": [{"price": ".97", "size": "100"}],
            "hash": "sibling-burst",
            "timestamp": int(burst_at.timestamp() * 1000),
        }
    )
    sibling_burst = replace(sibling, book=sibling_burst_book)

    _, signals = engine.market_update(
        [sibling_burst, current],
        {"no-sibling": sibling_burst_book, "no": current.book},
        burst_at,
        [MarketTrade("no", Decimal("0.99"), Decimal(10), "BUY", burst_at)],
    )

    target_signal = next(item for item in signals if item.token_id == "no")
    assert target_signal.passive_burst_context == context
    assert target_signal.passive_burst_samples >= 20
    assert target_signal.passive_burst_ready is True
    assert target_signal.allowed is True


def test_fresh_irreversible_report_can_be_first_mover_before_buy_flow() -> None:
    now = datetime(2026, 8, 20, 5, 0, 10, tzinfo=UTC)
    candidate = _candidate(now, ".95", ".96", bid_size="100", ask_size="100")
    candidate.book.asks[Decimal("0.99")] = Decimal(500)
    candidate = replace(
        candidate,
        extrema=replace(
            candidate.extrema,
            latest_observed_at=now - timedelta(seconds=30),
            latest_received_at=now,
            latest_source="checkwx_metar",
        ),
        primary_extrema=replace(
            candidate.extrema,
            latest_observed_at=now - timedelta(seconds=30),
            latest_received_at=now,
            latest_provider_received_at=now,
            latest_source="wunderground_daily_observations",
        ),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_rapid_exit_thin_queue_shares=Decimal(50),
        paper_rapid_exit_max_visible_queue_shares=Decimal(1000),
        paper_first_mover_enabled=True,
        paper_first_mover_max_arrival_age_seconds=20,
        paper_first_mover_max_observation_lag_seconds=90,
        paper_require_passive_burst=True,
    )

    engine = PaperTradingEngine(settings)
    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.signals[-1].first_mover_observation is True
    assert engine.signals[-1].passive_burst_ready is True
    assert engine.signals[-1].observation_source == "wunderground_daily_observations"


def test_primary_plus_one_secondary_agreeing_gets_the_corroboration_probability() -> None:
    """Contractual source + one fast secondary independently agreeing is
    stronger evidence than either alone -- including a bare primary-only
    call, which otherwise carries the same flat 0.999 as everything else.
    Sizing/pacing still follow the `single_source` tier's own rules (only
    one fast secondary is present); it is specifically the *probability*
    that reflects the extra, independent contractual confirmation.
    """

    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    candidate = replace(
        candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
        # Same crossing as the secondary -- the contractual source agrees
        # independently, unlike the disagreement fixture above.
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(25)),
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
            paper_first_mover_single_source_max_order_notional=Decimal(5),
            paper_first_mover_single_source_confirmation_seconds=0,
            paper_quarantined_station_ids="",
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "single_source"
    assert signal.model_probability == Decimal("0.9995")


def test_fresh_single_secondary_source_uses_bounded_first_mover_lane() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    candidate = replace(
        candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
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
            paper_first_mover_single_source_max_order_notional=Decimal(5),
            paper_first_mover_single_source_confirmation_seconds=0,
            paper_quarantined_station_ids="",
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "single_source"
    assert signal.confirming_sources == ("noaa_aviation_weather",)
    assert signal.primary_source_disagreement is True
    assert signal.model_probability == Decimal("0.997")
    assert engine.account(now).open_positions == 1
    assert engine.account(now).deployed <= Decimal(5)


def test_first_mover_default_observation_lag_tolerates_realistic_reporting_cadence() -> None:
    """The default used to be 90s -- tight enough that the tier fired zero
    times in the bot's entire history, because most stations are hourly
    METAR whose real observed-at-to-received-at lag runs 500-1900s even on
    the fast feeds. This is the same scenario as
    `test_fresh_single_secondary_source_uses_bounded_first_mover_lane`, but
    without passing `paper_first_mover_max_observation_lag_seconds` at all --
    proving the raised default (1800s) is what actually matters in
    production, not just a test-only override.
    """

    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    candidate = replace(
        candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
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
            paper_first_mover_single_source_max_order_notional=Decimal(5),
            paper_first_mover_single_source_confirmation_seconds=0,
            paper_quarantined_station_ids="",
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "single_source"


def test_lone_single_source_reading_waits_for_corroboration_before_firing() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    candidate = replace(
        candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_primary_source_confirmation=True,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_first_mover_secondary_enabled=True,
        paper_first_mover_single_source_enabled=True,
        paper_first_mover_max_observation_lag_seconds=900,
        paper_first_mover_single_source_max_order_notional=Decimal(5),
        paper_first_mover_single_source_confirmation_seconds=20,
        paper_quarantined_station_ids="",
    )
    engine = PaperTradingEngine(settings)

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "first_mover_single_source_awaiting_corroboration" in signal.reasons
    assert engine.account(now).open_positions == 0

    # A second, independent source confirms the same crossing 5s later --
    # this should now fire immediately as the stronger two_source tier
    # instead of waiting out the rest of the corroboration window.
    later = now + timedelta(seconds=5)
    later_candidate = _candidate(later, ".91", ".92", bid_size="100", ask_size="100")
    later_secondary = replace(secondary, latest_received_at=later)
    twc = replace(
        secondary,
        latest_observed_at=later - timedelta(seconds=60),
        latest_received_at=later,
        latest_source="twc_currents_on_demand",
    )
    confirmed_candidate = replace(
        later_candidate,
        extrema=later_secondary,
        secondary_extrema=(later_secondary, twc),
        primary_extrema=replace(later_candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine.cycle([confirmed_candidate], later)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "two_source"
    assert engine.account(later).open_positions == 1


def test_lone_single_source_reading_fires_once_the_wait_window_elapses() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    candidate = replace(
        candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_primary_source_confirmation=True,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_first_mover_secondary_enabled=True,
        paper_first_mover_single_source_enabled=True,
        paper_first_mover_max_observation_lag_seconds=900,
        paper_first_mover_single_source_max_order_notional=Decimal(5),
        paper_first_mover_single_source_confirmation_seconds=20,
        paper_quarantined_station_ids="",
    )
    engine = PaperTradingEngine(settings)

    engine.cycle([candidate], now)
    assert engine.signals[-1].allowed is False

    # Still just the one source, but the wait window has now fully elapsed --
    # the lone reading is allowed to fire rather than being blocked forever.
    later = now + timedelta(seconds=21)
    later_candidate = _candidate(later, ".91", ".92", bid_size="100", ask_size="100")
    later_secondary = replace(secondary, latest_received_at=later)
    later_candidate = replace(
        later_candidate,
        extrema=later_secondary,
        secondary_extrema=(later_secondary,),
        primary_extrema=replace(later_candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine.cycle([later_candidate], later)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "single_source"
    assert engine.account(later).open_positions == 1


def test_lone_primary_reading_waits_for_corroboration_before_firing() -> None:
    # Mirror of the single-source tests above, but for the other side of the
    # KNYC bug: a primary/contractual reading with no fast secondary source
    # backing it up must wait too, and fires immediately once one shows up.
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    settings = Settings(
        execution_mode="paper",
        paper_require_primary_source_confirmation=True,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_first_mover_secondary_enabled=True,
        paper_first_mover_single_source_enabled=True,
        paper_first_mover_max_observation_lag_seconds=900,
        paper_first_mover_single_source_confirmation_seconds=0,
        paper_first_mover_primary_confirmation_seconds=20,
        paper_quarantined_station_ids="",
    )
    engine = PaperTradingEngine(settings)

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "first_mover_primary_awaiting_corroboration" in signal.reasons
    assert engine.account(now).open_positions == 0

    # A fast secondary source confirms the same crossing 5s later -- this
    # should now fire immediately instead of waiting out the rest of the
    # corroboration window.
    later = now + timedelta(seconds=5)
    later_candidate = _candidate(later, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        later_candidate.extrema,
        latest_observed_at=later - timedelta(seconds=60),
        latest_received_at=later,
        latest_source="noaa_aviation_weather",
    )
    confirmed_candidate = replace(
        later_candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
        primary_extrema=replace(later_candidate.extrema, latest_received_at=later),
    )
    engine.cycle([confirmed_candidate], later)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert engine.account(later).open_positions == 1


def test_lone_primary_reading_fires_once_the_wait_window_elapses() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    settings = Settings(
        execution_mode="paper",
        paper_require_primary_source_confirmation=True,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_first_mover_secondary_enabled=True,
        paper_first_mover_single_source_enabled=True,
        paper_first_mover_max_observation_lag_seconds=900,
        paper_first_mover_single_source_confirmation_seconds=0,
        paper_first_mover_primary_confirmation_seconds=20,
        paper_quarantined_station_ids="",
    )
    engine = PaperTradingEngine(settings)

    engine.cycle([candidate], now)
    assert engine.signals[-1].allowed is False

    # Still just the primary source, but the wait window has now fully
    # elapsed -- the lone reading is allowed to fire rather than being
    # blocked forever.
    later = now + timedelta(seconds=21)
    later_candidate = _candidate(later, ".91", ".92", bid_size="100", ask_size="100")
    later_candidate = replace(
        later_candidate,
        primary_extrema=replace(later_candidate.extrema, latest_received_at=later),
    )
    engine.cycle([later_candidate], later)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "contractual"
    assert engine.account(later).open_positions == 1


def test_first_mover_crosses_the_spread_immediately_by_default() -> None:
    """2026-09-11: measured 0% fill rate on the live VPS across 13,398
    first_mover_single_source/two_source orders -- every single one died to
    maker_ttl_expired. By the time the old universal 5s aggressive-after
    delay elapsed, the ask had already moved past what the net-edge check
    re-verifies at that moment, so a first-mover order could rest passively
    but could never win the race it exists to win. The fix: first-mover
    signals get their own default (0s) instead of waiting on the generic
    delay, so the very next book update can already cross the spread.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0)
    )
    engine.cycle([_candidate(now, ".95", ".97")], now)

    # One second later -- nowhere near the old 5s window -- the very next
    # book update already finds the resting order eligible to cross.
    fill_time = now + timedelta(seconds=1)
    engine.cycle([_candidate(fill_time, ".95", ".97")], fill_time)

    assert engine.account(fill_time).open_positions == 1
    position = engine.positions["market-1"]
    assert position.average_entry > Decimal("0.97")


def test_first_mover_order_expires_on_its_own_shorter_clock() -> None:
    """2026-09-11: a first-mover order that survives its own first second or

    two essentially never fills at all -- but under the old universal 300s
    TTL it kept reserving its notional out of the shared deploy budget the
    whole time anyway. That reservation is what starved a fully-authorized
    Singapore signal of any cash to size an order with while 7 first-mover
    orders sat holding $211 of a $215.82 budget, none of them realistically
    going to fill. Give this tier its own much shorter clock so unfilled
    reservations free that cash back roughly 10x faster.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            # Isolate the TTL under test from the immediate-cross feature.
            paper_first_mover_aggressive_after_seconds=120,
        )
    )
    engine.cycle([_candidate(now, ".94", ".95")], now)
    order = _open_entry_order(engine)
    assert order.expires_at == now + timedelta(seconds=30)

    still_resting = now + timedelta(seconds=20)
    engine.cycle([_candidate(still_resting, ".94", ".95")], still_resting)
    assert engine.orders[order.order_id].status == "OPEN"

    past_ttl = now + timedelta(seconds=31)
    engine.cycle([_candidate(past_ttl, ".94", ".95")], past_ttl)
    assert engine.orders[order.order_id].status == "EXPIRED"


def test_passive_history_expiry_matches_a_full_rescan() -> None:
    """The prefix drop must retain exactly what a linear filter would.

    Expiry runs on every book update across every tracked token, so it uses a
    boundary search rather than rebuilding each list. That is only safe while
    it keeps the identical items, including the 200-entry cap.
    """

    from weather_trader.paper.engine import _BurstBookObservation

    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))
    now = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)
    window = engine._settings.paper_passive_burst_history_seconds
    cutoff = now - timedelta(seconds=window)

    def observation(seconds_ago: float) -> _BurstBookObservation:
        return _BurstBookObservation(
            observed_at=now - timedelta(seconds=seconds_ago),
            event_id="e1",
            best_bid=Decimal("0.5"),
            best_ask=Decimal("0.6"),
            exit_queue=Decimal(0),
        )

    histories = {
        # Straddles the boundary, entirely fresh, entirely stale, and long
        # enough that the cap bites before the window does.
        "mixed": [observation(age) for age in (window + 30, window + 1, 5, 1)],
        "fresh": [observation(age) for age in (9, 6, 3)],
        "stale": [observation(age) for age in (window + 5, window + 2)],
        "capped": [observation(window - i * 0.1) for i in range(260)],
    }
    engine._burst_book_history = {k: list(v) for k, v in histories.items()}
    expected = {}
    for token_id, history in histories.items():
        retained = [item for item in history if item.observed_at >= cutoff]
        if retained:
            expected[token_id] = retained[-200:]

    engine._observe_passive_candidates([], now)

    assert engine._burst_book_history == expected
    assert "stale" not in engine._burst_book_history
    assert len(engine._burst_book_history["capped"]) == 200


def test_observation_at_or_before_matches_a_reverse_scan() -> None:
    """The bisect replacement must find exactly what a linear scan would.

    _observe_passive_candidates calls this per tracked token on every book
    update, so it was rewritten from a reverse scan to a bisect; this locks
    the two searches to identical results across the boundary cases.
    """

    from weather_trader.paper.engine import PaperTradingEngine, _BurstBookObservation

    base = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)

    def observation(seconds: float) -> _BurstBookObservation:
        return _BurstBookObservation(
            observed_at=base + timedelta(seconds=seconds),
            event_id="e1",
            best_bid=Decimal("0.5"),
            best_ask=Decimal("0.6"),
            exit_queue=Decimal(0),
        )

    def reverse_scan(history, cutoff):
        return next(
            (item for item in reversed(history) if item.observed_at <= cutoff), None
        )

    history = [observation(s) for s in (0, 1, 1, 3, 5, 5, 8)]
    cases = [
        base + timedelta(seconds=-1),  # before everything
        base + timedelta(seconds=0),  # exact match on the first entry
        base + timedelta(seconds=1),  # exact match on a duplicate timestamp
        base + timedelta(seconds=2),  # strictly between two entries
        base + timedelta(seconds=5),  # exact match on a later duplicate
        base + timedelta(seconds=9),  # after everything
    ]
    for cutoff in cases:
        expected = reverse_scan(history, cutoff)
        actual = PaperTradingEngine._observation_at_or_before(history, cutoff)
        assert actual is expected, f"cutoff={cutoff}"

    assert PaperTradingEngine._observation_at_or_before([], base) is None


def test_resting_entry_survives_when_only_a_secondary_source_still_seals_it() -> None:
    """A secondary seal is not a reversal.

    `_position_data_still_supports_outcome` consults only the primary and the
    entry's own station -- it was written for the stop-loss exemption. Pulling
    on its verdict alone would retire every two_source/single_source order the
    moment it was posted.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_aggressive_after_seconds=120,
            paper_first_mover_aggressive_after_seconds=120,
            paper_first_mover_order_ttl_seconds=120,
        )
    )
    engine.cycle([_candidate(now, ".94", ".95")], now)
    order = _open_entry_order(engine)

    later = now + timedelta(seconds=60)
    revised = _candidate(later, ".94", ".95")
    corrected = replace(revised.extrema, maximum_celsius=Decimal(20))
    still_sealed = replace(
        revised,
        extrema=corrected,
        primary_extrema=corrected,
        secondary_extrema=(revised.extrema,),
    )
    engine.cycle([still_sealed], later)

    assert engine.orders[order.order_id].status == "OPEN"
