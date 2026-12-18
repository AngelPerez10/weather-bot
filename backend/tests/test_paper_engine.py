from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from weather_trader.config import Settings
from weather_trader.domain.models import (
    DiscoveredMarket,
    Outcome,
    ResolutionSpec,
    RoundingMethod,
    StationType,
    TradeStatus,
)
from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.paper import (
    PaperCandidate,
    PaperOrder,
    PaperPosition,
    PaperTradingEngine,
    StationExtrema,
)
from weather_trader.paper.models import PaperClosedTrade
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    TemperatureQuestionParser,
)
from weather_trader.weather import EnsembleExtremeForecast


def _candidate(
    now: datetime, bid: str, ask: str, *, bid_size: str = "5", ask_size: str = "10"
) -> PaperCandidate:
    question = "Will the highest temperature in Paris be 23°C or below on August 7?"
    market = DiscoveredMarket(
        market_id="market-1",
        condition_id="condition",
        event_id="event",
        slug="paris-23-below",
        question=question,
        description="rules",
        resolution_source="https://www.wunderground.com/history/daily/fr/x/LFPB",
        outcomes=(
            Outcome(label="Yes", token_id="yes"),
            Outcome(label="No", token_id="no"),
        ),
        restricted=True,
        accepting_orders=True,
        rule_hash="a" * 64,
        status=TradeStatus.NO_TRADE,
        no_trade_reasons=("market_restricted", "primary_source_unverified"),
    )
    spec = ResolutionSpec(
        market_id="market-1",
        city="Paris",
        station_id="LFPB",
        station_type=StationType.ICAO,
        resolution_source=market.resolution_source,
        timezone="Europe/Paris",
        local_date=date(2026, 8, 7),
        unit="C",
        rounding_method=RoundingMethod.REPORTED_INTEGER,
        confidence=Decimal(0),
        ambiguities=("primary_source_unverified",),
        original_rules="rules",
        rules_hash="a" * 64,
    )
    book = LocalOrderBook("no")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "no",
            "bids": [{"price": bid, "size": bid_size}],
            "asks": [{"price": ask, "size": ask_size}],
            "hash": f"{bid}-{ask}",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    represented = TemperatureQuestionParser().parse(question)
    assert represented is not None
    extrema = StationExtrema("LFPB", date(2026, 8, 7), Decimal(25), Decimal(15), now)
    return PaperCandidate(
        market=market,
        spec=spec,
        represented=represented,
        extrema=extrema,
        primary_extrema=extrema,
        token_id="no",
        book=book,
    )


def _verified_contract(candidate: PaperCandidate) -> PaperCandidate:
    return replace(
        candidate,
        spec=candidate.spec.model_copy(update={"ambiguities": ()}),
        market=candidate.market.model_copy(update={"no_trade_reasons": ("market_restricted",)}),
    )


def test_larger_bankroll_keeps_daily_stop_and_station_budget() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(
        execution_mode="paper", paper_bankroll=Decimal(1000), paper_deploy_limit=Decimal(1000),
        paper_daily_loss_fraction=Decimal("0.015"), paper_station_day_loss_fraction=Decimal("0.03"),
        paper_first_mover_primary_confirmation_seconds=0, paper_require_contractual_seal=True,
    ))
    candidate = _verified_contract(_candidate(now, ".94", ".95"))
    signal = engine._signal(candidate, now)
    assert signal.allowed
    assert engine._station_day_headroom(signal) == Decimal(30)
    engine.closed_trades.append(PaperClosedTrade(
        trade_id="prior", market_id="other", title="Other", city="Other", target_date=now.date(),
        outcome="No", entry_average=Decimal("0.75"), exit_price=Decimal(0),
        shares=Decimal(20), pnl=Decimal(-15), closed_at=now, reason="market_resolution_loss",
    ))
    engine.realized_pnl = Decimal(-15)
    blocked = engine._signal(candidate, now)
    assert not blocked.allowed
    assert "daily_loss_limit_reached" in blocked.reasons
    assert engine._station_day_headroom(blocked) == Decimal("29.55")


def test_contractual_seal_cannot_be_waived_by_forecast_or_secondary_feeds() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper", paper_require_contractual_seal=True,
        paper_first_mover_primary_confirmation_seconds=0,
        paper_first_mover_secondary_enabled=True, paper_first_mover_enabled=True,
        paper_probabilistic_entry_enabled=True,
    )
    engine = PaperTradingEngine(settings)
    verified = _verified_contract(_candidate(now, ".94", ".95"))
    assert engine._signal(verified, now).allowed
    secondary = tuple(
        replace(verified.extrema, latest_source=source)
        for source in ("noaa_aviation_weather", "checkwx_metar")
    )
    for unsafe in (
        _verified_contract(_wide_book_probabilistic_candidate(now)),
        _candidate(now, ".94", ".95"),
        replace(verified, primary_extrema=None, secondary_extrema=secondary),
        replace(verified, primary_extrema=replace(verified.extrema, maximum_celsius=Decimal(22)),
                secondary_extrema=secondary),
        replace(verified, primary_extrema=replace(verified.extrema, latest_received_at=now - timedelta(hours=1))),
        replace(verified, spec=verified.spec.model_copy(update={"resolution_basis_conflict": True})),
        replace(verified, spec=verified.spec.model_copy(update={"unit": "F"})),
    ):
        signal = engine._signal(unsafe, now)
        assert not signal.allowed
        assert "contractual_seal_required" in signal.reasons


@pytest.mark.parametrize("flash", [True, False])
def test_contractual_seal_rechecked_before_pending_entry_fills(flash: bool) -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    for intact in (True, False):
        engine = PaperTradingEngine(Settings(
            execution_mode="paper", paper_require_contractual_seal=True,
            paper_taker_simulation_latency_ms=250,
            paper_monotonic_flash_entry=flash,
            paper_first_mover_primary_confirmation_seconds=0,
        ))
        engine.cycle([_verified_contract(_candidate(now, ".94", ".95", ask_size="50"))], now)
        assert engine.account(now).open_orders == 1
        assert engine.account(now).open_positions == 0
        later = now + timedelta(milliseconds=250)
        assert next(iter(engine.orders.values())).aggressive_after == later
        candidate = _verified_contract(_candidate(later, ".94", ".95", ask_size="50"))
        if not intact:
            candidate = replace(candidate, primary_extrema=None)
        engine.cycle([candidate], later, evaluate_entries=False)
        assert engine.account(later).open_positions == int(intact)
        if not intact:
            assert next(iter(engine.orders.values())).cancel_reason == "contractual_seal_required"
            assert engine.account(later).reserved_for_orders == 0


def test_paper_engine_liquidates_full_position_at_099() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))
    engine.cycle([_candidate(now, ".94", ".95")], now)
    assert engine.account(now).reserved_for_orders <= Decimal(12)
    assert engine.account(now).open_orders == 1

    fill_time = now + timedelta(seconds=15)
    engine.cycle(
        [_candidate(fill_time, ".93", ".94")],
        fill_time,
        [MarketTrade("no", Decimal("0.94"), Decimal(20), "SELL", fill_time)],
    )
    assert engine.account(now).open_positions == 1
    assert engine.account(now).deployed <= Decimal(12)

    engine.cycle(
        [_candidate(now + timedelta(seconds=30), ".98", ".99")],
        now + timedelta(seconds=30),
    )
    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades

    engine.cycle(
        [
            _candidate(
                now + timedelta(seconds=35),
                ".99",
                "1.00",
                bid_size="20",
            )
        ],
        now + timedelta(seconds=35),
    )
    assert engine.account(now).open_positions == 0
    assert engine.closed_trades[0].reason == "full_exit_0.99"


def test_disconnected_cycle_blocks_entries_but_keeps_exit_management() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))

    engine.cycle(
        [_candidate(now, ".94", ".95")],
        now,
        allow_new_entries=False,
    )
    assert engine.account(now).open_orders == 0
    assert engine.account(now).open_positions == 0

    engine.cycle([_candidate(now, ".94", ".95")], now)
    fill_time = now + timedelta(seconds=15)
    engine.cycle(
        [_candidate(fill_time, ".93", ".94")],
        fill_time,
        [MarketTrade("no", Decimal("0.94"), Decimal(20), "SELL", fill_time)],
    )
    assert engine.account(fill_time).open_positions == 1

    exit_time = fill_time + timedelta(seconds=5)
    engine.cycle(
        [_candidate(exit_time, ".99", "1.00", bid_size="20")],
        exit_time,
        allow_new_entries=False,
    )

    assert engine.account(exit_time).open_positions == 0
    assert engine.closed_trades[-1].exit_price == Decimal("0.99")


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


def test_fast_exit_waits_for_confirmed_later_book() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".90",
        bid_size="50",
        ask_size="50",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_fast_exit_liquidity=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.closed_trades == []

    refreshed_at = now + timedelta(seconds=3)
    changed, _ = engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        refreshed_at,
    )
    assert changed is False
    assert engine.account(refreshed_at).open_positions == 1

    refreshed = _candidate(
        refreshed_at,
        ".99",
        ".90",
        bid_size="50",
        ask_size="50",
    )
    engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        refreshed_at,
    )

    assert engine.account(refreshed_at).open_positions == 0
    assert len(engine.closed_trades) == 1
    assert engine.closed_trades[0].exit_price == Decimal("0.99")
    assert engine.closed_trades[0].closed_at == refreshed_at
    assert engine.closed_trades[0].hold_seconds == Decimal(3)
    assert engine.closed_trades[0].exit_fee > 0


def test_websocket_market_update_enters_and_exits_without_rest_cycle() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".84",
        bid_size="50",
        ask_size="50",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_fast_exit_liquidity=True,
            paper_max_order_notional=Decimal(20),
        )
    )

    changed, signals = engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        now,
    )

    assert changed is True
    assert signals and signals[0].allowed is True
    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0

    refreshed_at = now + timedelta(seconds=5)
    refreshed = _candidate(
        refreshed_at,
        ".99",
        ".84",
        bid_size="50",
        ask_size="50",
    )
    changed, _ = engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        refreshed_at,
    )

    assert changed is True
    assert engine.account(refreshed_at).open_positions == 0
    assert len(engine.closed_trades) == 1
    assert engine.closed_trades[0].entry_average < Decimal("0.85")
    assert engine.closed_trades[0].exit_price == Decimal("0.99")
    # A low quote is sized by the common order/exposure gates rather than an
    # artificial price-band cap.
    assert engine.closed_trades[0].pnl > Decimal("3.00")


def test_exit_target_never_sells_below_what_a_position_paid() -> None:
    """2026-09-05 London loss: entry 0.99095, exit 0.99, -$0.03.

    `_arm_exit_orders` used to arm every position's exit at the flat
    `paper_exit_final` (0.99) regardless of what it actually paid -- fine
    while every entry was priced below 0.99, but `_sealed_maker_ceiling` can
    now price an entry above it (settlement-based economics, same day). The
    first 0.99 bid then flipped the position out for LESS than its own cost.

    2026-09-21: this is no longer mitigated by bumping the armed target above
    cost -- an entry this close to par (>= paper_fast_entry_floor) now skips
    the competing sell entirely (`_holds_for_settlement`) and rides to actual
    settlement instead, which structurally prevents the loss rather than
    capping it.
    """

    opened_at = datetime(2026, 8, 7, 20, tzinfo=UTC)
    call_time = opened_at + timedelta(seconds=5)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_exit_confirmation_seconds=0)
    )
    position = PaperPosition(
        position_id="p1",
        market_id="market-1",
        token_id="no",
        title="Will the highest temperature in London be 22C on September 5?",
        city="London",
        target_date=date(2026, 9, 5),
        outcome="No",
        opened_at=opened_at,
        shares=Decimal(10),
        average_entry=Decimal("0.99095"),
        cost_basis=Decimal("9.9095"),
        mark_price=Decimal("0.99095"),
        unrealized_pnl=Decimal(0),
    )
    engine.positions[position.market_id] = position
    book = _one_sided_candidate(call_time, "0.99").book

    engine._arm_exit_orders({"no": book}, call_time)

    armed = engine.positions["market-1"]
    assert armed.exit_order_submitted_at is None

    # The exact scenario that caused the real loss: a bid arrives at the OLD
    # flat target (0.99), which is below what the position paid. It must not
    # be enough to close the position.
    closed = engine._mark_and_exit({"no": book}, call_time)
    assert closed == 0
    assert "market-1" in engine.positions
    assert not engine.closed_trades


def test_entry_immediately_arms_full_gtc_exit_and_real_buy_fills_it() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".80",
        ".78",
        bid_size="50",
        ask_size="20",
    )
    candidate.book.asks[Decimal("0.99")] = Decimal(20)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_exit_confirmation_seconds=3,
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    position = engine.positions["market-1"]
    assert position.exit_order_submitted_at == now
    assert position.exit_order_price == Decimal("0.99")
    assert position.exit_queue_ahead_shares == Decimal(20)

    fill_at = now + timedelta(seconds=3)
    engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        fill_at,
        [MarketTrade("no", Decimal("0.99"), Decimal(100), "BUY", fill_at)],
    )

    assert engine.account(fill_at).open_positions == 0
    assert engine.closed_trades[-1].reason == "full_gtc_exit_0.99"
    assert engine.closed_trades[-1].exit_price == Decimal("0.99")


def test_stop_loss_closes_position_after_sustained_adverse_repricing() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".80", ".78", bid_size="50", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_exit_confirmation_seconds=3,
            paper_stop_loss_enabled=True,
            paper_stop_loss_price=Decimal("0.05"),
            paper_stop_loss_confirmation_seconds=10,
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)
    assert engine.account(now).open_positions == 1

    # Market reprices hard against us, and the station data itself has gone
    # ambiguous (no longer monotonically confirming "No") -- the data-based
    # bypass only holds a position through *price* noise while the entry's
    # own reading still supports it, so once that reading is no longer
    # confirming, the stop-loss falls back to its normal price-based
    # behavior. A single bad tick must not trigger the exit -- the countdown
    # only starts here.
    crash_at = now + timedelta(seconds=4)
    crashed = _candidate(crash_at, ".03", ".05", bid_size="50", ask_size="20")
    crashed = replace(
        crashed,
        extrema=replace(crashed.extrema, maximum_celsius=Decimal(20)),
        primary_extrema=replace(crashed.primary_extrema, maximum_celsius=Decimal(20)),
    )
    engine.market_update([crashed], {crashed.token_id: crashed.book}, crash_at)
    assert engine.account(crash_at).open_positions == 1
    assert not engine.closed_trades

    # Still within the confirmation window: stays open.
    still_low_at = crash_at + timedelta(seconds=5)
    still_low = _candidate(still_low_at, ".03", ".05", bid_size="50", ask_size="20")
    still_low = replace(
        still_low,
        extrema=replace(still_low.extrema, maximum_celsius=Decimal(20)),
        primary_extrema=replace(still_low.primary_extrema, maximum_celsius=Decimal(20)),
    )
    engine.market_update([still_low], {still_low.token_id: still_low.book}, still_low_at)
    assert engine.account(still_low_at).open_positions == 1
    assert not engine.closed_trades

    # The adverse price held continuously past the confirmation window: cut
    # the loss instead of riding it to settlement.
    trigger_at = crash_at + timedelta(seconds=11)
    triggered = _candidate(trigger_at, ".03", ".05", bid_size="50", ask_size="20")
    triggered = replace(
        triggered,
        extrema=replace(triggered.extrema, maximum_celsius=Decimal(20)),
        primary_extrema=replace(triggered.primary_extrema, maximum_celsius=Decimal(20)),
    )
    engine.market_update([triggered], {triggered.token_id: triggered.book}, trigger_at)

    assert engine.account(trigger_at).open_positions == 0
    assert engine.closed_trades[-1].reason == "stop_loss_protective_exit"
    assert engine.closed_trades[-1].exit_price == Decimal("0.03")
    assert engine.closed_trades[-1].pnl < 0
    # The loss is capped near the stop threshold, not left to ride to zero.
    assert engine.closed_trades[-1].pnl > -engine.closed_trades[-1].entry_fee - (
        engine.closed_trades[-1].shares * Decimal("0.9")
    )


def test_stop_loss_recovery_cancels_the_countdown() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".80", ".78", bid_size="50", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_exit_confirmation_seconds=3,
            paper_stop_loss_enabled=True,
            paper_stop_loss_price=Decimal("0.05"),
            paper_stop_loss_confirmation_seconds=10,
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    # The station data itself has gone ambiguous alongside the price crash,
    # same as above -- otherwise the data-based bypass would hold the
    # position through this purely price-driven test scenario.
    crash_at = now + timedelta(seconds=4)
    crashed = _candidate(crash_at, ".03", ".05", bid_size="50", ask_size="20")
    crashed = replace(
        crashed,
        extrema=replace(crashed.extrema, maximum_celsius=Decimal(20)),
        primary_extrema=replace(crashed.primary_extrema, maximum_celsius=Decimal(20)),
    )
    engine.market_update([crashed], {crashed.token_id: crashed.book}, crash_at)
    assert engine.positions["market-1"].stop_loss_since == crash_at

    # Price recovers above the stop threshold: the countdown resets.
    recovered_at = crash_at + timedelta(seconds=2)
    recovered = _candidate(recovered_at, ".50", ".52", bid_size="50", ask_size="20")
    engine.market_update([recovered], {recovered.token_id: recovered.book}, recovered_at)
    assert engine.positions["market-1"].stop_loss_since is None

    # Even after another crash, only 9s have elapsed since the fresh reset --
    # not enough on its own to trigger without a new full confirmation window.
    recrash_at = recovered_at + timedelta(seconds=9)
    recrashed = _candidate(recrash_at, ".03", ".05", bid_size="50", ask_size="20")
    recrashed = replace(
        recrashed,
        extrema=replace(recrashed.extrema, maximum_celsius=Decimal(20)),
        primary_extrema=replace(recrashed.primary_extrema, maximum_celsius=Decimal(20)),
    )
    engine.market_update([recrashed], {recrashed.token_id: recrashed.book}, recrash_at)
    assert engine.account(recrash_at).open_positions == 1
    assert not engine.closed_trades


def test_stop_loss_is_bypassed_while_station_data_still_supports_the_entry() -> None:
    # The KLGA NYC loss: NOAA recorded the day's extreme twice, never revised
    # it, yet the price-based stop-loss still fired on a temporary bid
    # collapse in a thin book. A crash in price alone -- with the station's
    # own reading unchanged and still confirming -- must not trigger it.
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".80", ".78", bid_size="50", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_exit_confirmation_seconds=3,
            paper_stop_loss_enabled=True,
            paper_stop_loss_price=Decimal("0.50"),
            paper_stop_loss_confirmation_seconds=10,
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)
    assert engine.account(now).open_positions == 1

    # Book goes thin and the price collapses well past the stop threshold,
    # but the station data (still the default max=25C, well past the
    # represented 23C boundary) never changed.
    crash_at = now + timedelta(seconds=4)
    crashed = _candidate(crash_at, ".03", ".05", bid_size="50", ask_size="20")
    engine.market_update([crashed], {crashed.token_id: crashed.book}, crash_at)
    assert engine.positions["market-1"].stop_loss_since is None

    # Well past what would have been the confirmation window: still open,
    # still no closed trades, because the data never stopped confirming it.
    still_low_at = crash_at + timedelta(seconds=30)
    still_low = _candidate(still_low_at, ".03", ".05", bid_size="50", ask_size="20")
    engine.market_update([still_low], {still_low.token_id: still_low.book}, still_low_at)
    assert engine.account(still_low_at).open_positions == 1
    assert not engine.closed_trades


def test_resting_exit_queue_shrinks_when_visible_asks_are_cancelled() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_exit_confirmation_seconds=3,
    )
    engine = PaperTradingEngine(settings)
    candidate = _candidate(now, ".80", ".78", bid_size="50", ask_size="20")
    candidate.book.asks[Decimal("0.99")] = Decimal(20)
    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)
    assert engine.positions["market-1"].exit_queue_ahead_shares == Decimal(20)

    refreshed_at = now + timedelta(seconds=3)
    refreshed = _candidate(refreshed_at, ".80", ".99", bid_size="50", ask_size="5")
    engine.market_update([refreshed], {refreshed.token_id: refreshed.book}, refreshed_at)
    assert engine.positions["market-1"].exit_queue_ahead_shares == Decimal(5)

    fill_at = refreshed_at + timedelta(seconds=1)
    engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        fill_at,
        [MarketTrade("no", Decimal("0.99"), Decimal(30), "BUY", fill_at)],
    )
    assert engine.account(fill_at).open_positions == 0
    assert engine.closed_trades[-1].reason == "full_gtc_exit_0.99"


def test_restored_position_keeps_market_key_and_can_close() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_fast_exit_liquidity=True,
        paper_max_order_notional=Decimal(20),
    )
    engine = PaperTradingEngine(settings)
    candidate = _candidate(now, ".99", ".84", bid_size="50", ask_size="50")
    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    restored = PaperTradingEngine(settings)
    restored.restore(
        cash=engine.cash,
        realized_pnl=engine.realized_pnl,
        high_water_realized_profit=engine.high_water_realized_profit,
        wins=engine.wins,
        losses=engine.losses,
        fills_today=engine.fills_today,
        orders=list(engine.orders.values()),
        positions=list(engine.positions.values()),
        closed_trades=list(engine.closed_trades),
    )
    assert set(restored.positions) == {"market-1"}

    refreshed_at = now + timedelta(seconds=3)
    refreshed = _candidate(refreshed_at, ".99", "1.00", bid_size="50", ask_size="50")
    restored.market_update([refreshed], {refreshed.token_id: refreshed.book}, refreshed_at)
    assert restored.account(refreshed_at).open_positions == 0
    assert restored.closed_trades[-1].reason == "full_exit_0.99"


def test_irreversible_value_entry_does_not_require_prefilled_099_buyer() -> None:
    now = datetime(2026, 8, 17, 12, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal("0.5"),
            paper_monotonic_flash_entry=True,
            paper_require_fast_exit_liquidity=True,
            paper_max_order_notional=Decimal(20),
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    assert engine.account(now).open_positions == 1
    position = engine.positions["market-1"]
    assert position.exit_order_price == Decimal("0.99")
    assert position.exit_order_submitted_at == now


def test_entry_above_098_still_requires_prefilled_complete_exit() -> None:
    now = datetime(2026, 8, 17, 12, tzinfo=UTC)
    candidate = _candidate(now, ".97", ".985", bid_size="20", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal("0.5"),
            paper_monotonic_flash_entry=True,
            paper_require_fast_exit_liquidity=True,
            paper_max_order_notional=Decimal(20),
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    assert engine.account(now).open_positions == 0
    assert "fast_exit_liquidity_insufficient" in engine.signals[-1].reasons


def test_fast_exit_rejects_depth_that_cannot_close_complete_position() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".90",
        bid_size="5",
        ask_size="50",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_fast_exit_liquidity=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0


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


def test_observation_only_strategy_rejects_ensemble_without_threshold_cross() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(29), upper=Decimal(29), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(27)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(27),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_allow_ensemble_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert "monotonic_confirmation_required" in engine.signals[-1].reasons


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


def test_rapid_exit_book_rejects_oversized_queue_but_enters_sealed_thin_queue() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    slow = _candidate(now, ".95", ".96", bid_size="100", ask_size="1200")
    slow.book.asks[Decimal("0.99")] = Decimal(1200)
    fast = _candidate(now, ".39", ".40", bid_size="100", ask_size="50")
    fast.book.asks[Decimal("0.99")] = Decimal(50)
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_rapid_exit_max_visible_queue_shares=Decimal(1000),
        paper_first_mover_enabled=False,
    )

    # A queue above the structural cap is still refused outright: too many
    # shares sit ahead of us at 0.99 for the exit to be quick.
    slow_engine = PaperTradingEngine(settings)
    slow_engine.cycle([slow], now)

    assert slow_engine.account(now).open_positions == 0
    assert "rapid_exit_book_not_ready" in slow_engine.signals[-1].reasons

    # A thin queue with no observed buy flow is no longer a veto once the
    # outcome is monotonically sealed. Demand at 0.99 forms *after* the report
    # is priced in, so requiring it beforehand rejects every correct entry.
    fast_engine = PaperTradingEngine(settings)
    fast_engine.cycle([fast], now)

    signal = fast_engine.signals[-1]
    assert signal.recent_buy_flow_shares == 0
    assert "thin_exit_queue_without_real_buy_flow" not in signal.reasons
    assert fast_engine.account(now).open_positions == 1


def test_rapid_exit_flow_accepts_queue_only_when_recent_buys_can_clear_it() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".95", ".96", bid_size="100", ask_size="100")
    candidate.book.asks[Decimal("0.99")] = Decimal(500)
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_rapid_exit_thin_queue_shares=Decimal(50),
        paper_rapid_exit_max_visible_queue_shares=Decimal(1000),
        paper_rapid_exit_max_projected_seconds=60,
        paper_first_mover_enabled=False,
    )

    # No observed flow, but the outcome is sealed: the projection still reports
    # the pessimistic 900s because nothing has traded, yet that alone no longer
    # blocks the entry.
    idle_engine = PaperTradingEngine(settings)
    idle_engine.cycle([candidate], now)
    idle_signal = idle_engine.signals[-1]
    assert idle_signal.recent_buy_flow_shares == 0
    assert idle_signal.projected_exit_seconds == Decimal(900)
    assert "rapid_exit_flow_too_slow" not in idle_signal.reasons
    assert idle_engine.account(now).open_positions == 1

    flowing_engine = PaperTradingEngine(settings)
    earlier = now - timedelta(seconds=6)
    earlier_candidate = _candidate(
        earlier, ".95", ".96", bid_size="100", ask_size="100"
    )
    earlier_candidate.book.asks[Decimal("0.99")] = Decimal(600)
    flowing_engine.cycle([earlier_candidate], earlier, evaluate_entries=False)
    flowing_engine.cycle(
        [candidate],
        now,
        [MarketTrade("no", Decimal("0.99"), Decimal(1000), "BUY", now)],
    )
    assert flowing_engine.account(now).open_positions == 1
    assert flowing_engine.signals[-1].recent_buy_flow_shares == Decimal(1000)
    assert flowing_engine.signals[-1].burst_buy_acceleration == Decimal(1000)
    assert flowing_engine.signals[-1].burst_exit_queue_reduction == Decimal(100)
    assert flowing_engine.signals[-1].projected_exit_seconds < Decimal(60)


def test_rapid_exit_flow_still_required_without_monotonic_confirmation() -> None:
    """Sealing the outcome is what lifts the flow gate -- nothing else does.

    Without a confirmation that the outcome is already irreversible, an entry
    still has to show it can actually get out, so the flow requirement must
    keep rejecting a silent book.
    """

    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".95", ".96", bid_size="100", ask_size="100")
    candidate.book.asks[Decimal("0.99")] = Decimal(500)
    # Age the supporting report past the irreversibility budget so neither the
    # first-mover tier nor the sealed route can vouch for it.
    stale = replace(
        candidate.extrema, latest_received_at=now - timedelta(seconds=600)
    )
    candidate = replace(candidate, extrema=stale, primary_extrema=stale)

    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_require_rapid_exit_book=True,
            paper_rapid_exit_thin_queue_shares=Decimal(50),
            paper_rapid_exit_max_visible_queue_shares=Decimal(1000),
            paper_rapid_exit_max_projected_seconds=60,
            paper_first_mover_enabled=False,
            paper_monotonic_confirmation_max_arrival_age_seconds=30,
        )
    )
    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is False
    # Without a seal the confirmation gate is the binding one and is what
    # `/porque` should surface; the rapid-exit reasons are no longer piled on
    # top once another gate has already refused the signal (2026-09-10 cleanup).
    assert "monotonic_confirmation_required" in signal.reasons
    assert engine.account(now).open_positions == 0


def test_rapid_exit_reasons_are_dropped_when_another_gate_already_blocks() -> None:
    """`/porque` used to list 5+ rapid-exit lines on every rejected signal even
    though 0 of 2728 live signals were ever held by that gate alone. Once any
    other gate has refused the signal, the rapid-exit reasons are noise and are
    no longer emitted -- `allowed` is unchanged, only the reported reasons are.
    """

    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    # Unsealed (report too stale to vouch), no forecast -> the confirmation gate
    # refuses it. Book is otherwise a silent thin one the rapid-exit gate would
    # also reject.
    candidate = _candidate(now, ".95", ".96", bid_size="100", ask_size="100")
    stale = replace(
        candidate.extrema, latest_received_at=now - timedelta(seconds=600)
    )
    candidate = replace(candidate, extrema=stale, primary_extrema=stale)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_confirmation_max_arrival_age_seconds=30,
            paper_require_rapid_exit_book=True,
            paper_require_fast_exit_path=False,
            paper_first_mover_enabled=False,
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "monotonic_confirmation_required" in signal.reasons
    assert not any(r.startswith("rapid_exit") for r in signal.reasons)
    assert "thin_exit_queue_without_real_buy_flow" not in signal.reasons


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


def test_lower_price_buy_flow_does_not_fake_fast_099_exit() -> None:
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
            paper_rapid_exit_thin_queue_shares=Decimal(50),
            paper_rapid_exit_max_visible_queue_shares=Decimal(1000),
            paper_rapid_exit_max_projected_seconds=60,
            paper_first_mover_enabled=False,
        )
    )

    engine.cycle(
        [candidate],
        now,
        [MarketTrade("no", Decimal("0.96"), Decimal(1000), "BUY", now)],
    )

    # The protection under test is the flow accounting itself: a 1000-share BUY
    # at 0.96 must never be counted as demand able to clear the 0.99 queue.
    # That still holds -- the flow reads zero and the projection stays at the
    # pessimistic 900s -- even though a sealed outcome now authorizes entry by
    # a different route.
    signal = engine.signals[-1]
    assert signal.recent_buy_flow_shares == 0
    assert signal.projected_exit_seconds == Decimal(900)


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


def test_contractual_source_disagreement_blocks_false_monotonic_certainty() -> None:
    now = datetime(2026, 8, 20, 2, 16, tzinfo=UTC)
    candidate = _candidate(now, ".87", ".88", bid_size="100", ask_size="100")
    candidate = replace(
        candidate,
        # METAR crossed above the represented 23-or-below range, while the
        # contractual Daily Observations table did not.
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(25)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_primary_source_confirmation=True,
            paper_primary_source_max_disagreement_celsius=Decimal(0),
            paper_quarantined_station_ids="",
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "primary_secondary_temperature_disagreement" in signal.reasons
    assert "station_disagreement" in signal.reasons
    assert signal.model_probability != Decimal("0.999")
    assert engine.signals[-1].recent_buy_flow_shares == 0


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


def test_targeted_entry_candidates_do_not_disable_other_position_exits() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_monotonic_flash_entry=True,
            paper_exit_confirmation_seconds=3,
        )
    )
    candidate = _candidate(now, ".95", ".96", bid_size="100", ask_size="100")
    engine.cycle([candidate], now)
    assert engine.account(now).open_positions == 1

    exit_at = now + timedelta(seconds=3)
    exit_candidate = _candidate(exit_at, ".99", "1.00", bid_size="100", ask_size="100")
    engine.cycle(
        [exit_candidate],
        exit_at,
        entry_candidates=[],
    )

    assert engine.account(exit_at).open_positions == 0
    assert engine.closed_trades[-1].exit_price == Decimal("0.99")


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


def test_value_lane_accepts_high_confidence_ensemble_confirmation() -> None:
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
            paper_allow_ensemble_confirmation=True,
            paper_ensemble_entry_floor=Decimal("0.70"),
            paper_fast_entry_floor=Decimal("0.97"),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.positions["market-1"].average_entry == Decimal("0.788580")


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


def _strict_price_signal(now, prob_members, *, strict_floor):
    """>98c candidate whose model probability is driven by the ensemble spread."""

    candidate = _candidate(now, ".982", ".99", bid_size="20", ask_size="20")
    hot = Decimal(24)
    members = (hot,) * prob_members + (Decimal(26),) * (182 - prob_members)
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
            member_maxima_celsius=members,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_fast_exit_liquidity=False,
            paper_forecast_flash_entry=True,
            paper_strict_price_min_probability=strict_floor,
        )
    )
    engine.cycle([candidate], now)
    return engine.signals[-1]


def test_strict_price_floor_is_configurable_below_0999() -> None:
    """The reference trader fills >98c on a ~99.7% ensemble read, not 99.9%.

    With the floor at its new 0.997 default a unanimous-enough ensemble clears
    the strict-price confidence gate; a genuinely less certain read still trips
    it. (A separate round-trip-profit gate may still hold the trade at this
    price -- this asserts only the confidence reason.)
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)

    confident = _strict_price_signal(now, 182, strict_floor=Decimal("0.997"))
    assert confident.model_probability >= Decimal("0.997")
    assert "strict_price_requires_probability_0.999" not in confident.reasons

    shakier = _strict_price_signal(now, 170, strict_floor=Decimal("0.997"))
    assert shakier.model_probability < Decimal("0.997")
    assert "strict_price_requires_probability_0.999" in shakier.reasons

    restored = _strict_price_signal(now, 182, strict_floor=Decimal("0.999"))
    assert "strict_price_requires_probability_0.999" in restored.reasons


def test_monotonic_only_mode_rejects_ensemble_confirmation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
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
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_probabilistic_entry_enabled=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0
    assert "monotonic_confirmation_required" in engine.signals[-1].reasons


def test_reference_style_accepts_unanimous_three_model_ensemble() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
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

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 1
    assert engine.signals[-1].model_probability > Decimal("0.995")
    assert engine.signals[-1].model_version == "open-meteo-icon-gefs-ecmwf-weathernext-v2"


def test_fresh_ensemble_can_use_last_valid_observation_within_one_hour() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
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
            paper_forecast_flash_entry=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 1


def test_high_confidence_forecast_crosses_097_ask_without_prefilled_099_buyer() -> None:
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

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.positions["market-1"].average_entry == Decimal("0.971455")


def test_fast_exit_path_requires_fresh_high_agreement_and_entry_depth() -> None:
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
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_fast_exit_path=True,
            paper_forecast_flash_entry=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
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


def test_ensemble_entry_waits_for_market_local_window() -> None:
    now = datetime(2026, 8, 7, 6, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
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
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_forecast_min_local_hour_maximum=10,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "ensemble_local_entry_window_not_open" in engine.signals[-1].reasons


def test_maximum_ensemble_entry_opens_at_reference_local_hour() -> None:
    # 12:00 UTC is 14:00 in Paris: the maximum-market reference window opens
    # (raised 10 -> 14 local 2026-09-08, see paper_forecast_min_local_hour_
    # maximum's docstring). A 2-point band, not an exact-equality bucket, so
    # this exercises only the general forecast-window gate under test, not
    # the later, stricter exact-bucket floor added 2026-09-07 (see
    # test_exact_bucket_probabilistic_entry_waits_for_the_extreme_window).
    now = datetime(2026, 8, 7, 12, tzinfo=UTC)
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

    assert engine.account(now).open_orders == 1


def test_city_local_peak_window_is_a_ranking_bonus_not_an_entry_gate() -> None:
    peak_time = datetime(2026, 8, 7, 12, 30, tzinfo=UTC)  # 14:30 in Paris
    off_peak_time = datetime(2026, 8, 7, 21, 0, tzinfo=UTC)  # 23:00 in Paris
    candidate = _candidate(peak_time, ".97", ".98")

    assert PaperTradingEngine._local_time_priority(candidate, peak_time) == Decimal("0.16")
    assert PaperTradingEngine._local_time_priority(candidate, off_peak_time) == Decimal(0)

    minimum = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(12), upper=Decimal(12), unit="C", kind="minimum"
        ),
    )
    dawn = datetime(2026, 8, 7, 3, 0, tzinfo=UTC)  # 05:00 in Paris
    assert PaperTradingEngine._local_time_priority(minimum, dawn) == Decimal("0.16")


def test_minimum_ensemble_entry_uses_early_reference_local_hour() -> None:
    # 00:00 UTC is 02:00 in Paris: minimum markets use the earlier clock. A
    # 2-point band, not an exact-equality bucket, so this exercises only the
    # general forecast-window gate under test, not the later, stricter
    # exact-bucket floor added 2026-09-07 (see
    # test_exact_bucket_probabilistic_entry_waits_for_the_extreme_window).
    now = datetime(2026, 8, 7, 0, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(12), upper=Decimal(13), unit="C", kind="minimum"
        ),
        extrema=replace(candidate.extrema, minimum_celsius=Decimal(15)),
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

    assert engine.account(now).open_orders == 1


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


def test_closed_market_resolution_settles_open_inventory_at_zero() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0))
    engine.cash = Decimal(280)
    engine.positions["market-1"] = PaperPosition(
        position_id="position-1",
        market_id="market-1",
        token_id="no",
        title="Will the highest temperature in Paris be 23°C?",
        city="Paris",
        target_date=date(2026, 8, 7),
        outcome="No",
        opened_at=now - timedelta(hours=2),
        shares=Decimal(20),
        average_entry=Decimal(1),
        cost_basis=Decimal(20),
        mark_price=Decimal("0.40"),
        unrealized_pnl=Decimal(-12),
    )

    status = engine.reconcile_closed_market("market-1", {"yes": Decimal(1), "no": Decimal(0)}, now)

    assert status == "settled_loss"
    assert not engine.positions
    assert engine.cash == Decimal(280)
    assert engine.realized_pnl == Decimal(-20)
    assert engine.closed_trades[-1].reason == "market_resolution_loss"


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


def _hold_to_resolution_settings(**overrides: object) -> Settings:
    base: dict[str, object] = dict(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_require_rapid_exit_book=True,
        paper_require_fast_exit_path=True,
        # Widen the general entry-spread gate so the thin book reaches the
        # book-speed gates the hold lane is meant to waive.
        paper_max_entry_spread=Decimal("0.50"),
        paper_fast_exit_max_spread=Decimal("0.02"),
        paper_quarantined_station_ids="",
    )
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_hold_to_resolution_lets_a_sealed_cheap_entry_through_a_thin_book() -> None:
    """A sealed fact at 0.88 with a wide book is only an exit-speed risk: it is
    held to resolution, so the rapid-exit gate must not veto it."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    # Observed max 25 already clears "23C or below", so "No" is a sealed fact.
    candidate = _candidate(now, ".55", ".88", bid_size="8", ask_size="8")
    engine = PaperTradingEngine(_hold_to_resolution_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.hold_to_resolution_entry is True
    assert signal.first_mover_tier == "contractual"
    assert "rapid_exit_book_not_ready" not in signal.reasons
    assert "fast_exit_path_not_ready" not in signal.reasons
    # Small size a thin book can absorb.
    assert engine.account(now).open_orders == 1
    assert engine.account(now).reserved_for_orders <= Decimal("25")


def test_hold_to_resolution_still_needs_a_real_margin() -> None:
    """At 0.96 the round trip barely profits after fees, so the lane must not
    open -- the normal rapid-exit gate still applies."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".55", ".96", bid_size="8", ask_size="8")
    engine = PaperTradingEngine(_hold_to_resolution_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.hold_to_resolution_entry is False
    assert signal.allowed is False
    # The lane declined on margin, so a book-speed gate refuses it -- shown as
    # the single binding reason now, not buried under the rapid-exit breakdown.
    assert "fast_exit_path_not_ready" in signal.reasons


def test_hold_to_resolution_never_opens_without_a_sealed_extreme() -> None:
    """An unsealed market is exactly what the exit gate protects against, so a
    cheap ask alone must not open the lane."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".55", ".88", bid_size="8", ask_size="8")
    # Pull every extreme below the 23C threshold: "23C or below" is undecided.
    unsealed = replace(candidate.extrema, maximum_celsius=Decimal(22))
    candidate = replace(
        candidate,
        extrema=unsealed,
        primary_extrema=unsealed,
        secondary_extrema=(),
    )
    engine = PaperTradingEngine(_hold_to_resolution_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.hold_to_resolution_entry is False
    assert signal.allowed is False
    assert "monotonic_confirmation_required" in signal.reasons


def test_hold_to_resolution_can_be_disabled() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".55", ".88", bid_size="8", ask_size="8")
    engine = PaperTradingEngine(
        _hold_to_resolution_settings(paper_hold_to_resolution_enabled=False)
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.hold_to_resolution_entry is False
    assert signal.allowed is False
    # With the lane off, a book-speed gate refuses the sealed cheap entry; that
    # is the reason surfaced now (rapid-exit reasons only show when they are the
    # sole blocker -- 2026-09-10 cleanup).
    assert "fast_exit_path_not_ready" in signal.reasons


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


def test_probabilistic_entry_stays_blocked_without_flow_evidence_when_lane_off() -> None:
    """A forecast-confirmed, non-sealed candidate needs the probabilistic lane.

    Requiring rapid-exit book readiness without any observed buy flow,
    first-mover report or passive-burst confirmation must still reject this
    candidate when the probabilistic lane is explicitly disabled, exactly as
    it did before that lane existed.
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
            paper_probabilistic_entry_enabled=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0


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


def test_probabilistic_entry_lane_fires_at_moderate_confidence_not_near_certainty() -> None:
    """2026-09-04: every other lane requires ~99%+ before it acts, which means
    every fill only ever happens once the market already agrees -- diagnosed
    the same day as a resting bid pinned at its own price ceiling for 10+
    hours with zero fills, competing against patient capital in an
    already-decided book. This lane exists to act earlier, on the forecast's
    own speed advantage, before the market has repriced. At the moderate
    default (80% probability floor, 5% minimum edge) a genuinely uncertain
    82%-confidence forecast at a 70c ask -- which the strict 99.5% lanes
    would refuse outright -- must be authorized.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".67", ".70", bid_size="20", ask_size="20")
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
            member_maxima_celsius=(Decimal(24),) * 150 + (Decimal(26),) * 32,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    # The moderate confidence band this lane exists for -- nowhere near the
    # 99.5% every other lane requires.
    assert Decimal("0.80") <= signal.model_probability < Decimal("0.90")
    assert signal.probabilistic_entry is True
    assert signal.allowed is True

    # The same candidate, with the general/strict gates' 99%+ style floor,
    # must stay refused -- proving this is the probabilistic lane's own,
    # deliberately lower bar doing the work, not an accidental loosening of
    # the shared gates every other lane still relies on.
    strict_engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_max_order_notional=Decimal(10),
            paper_probabilistic_entry_min_probability=Decimal("0.90"),
        )
    )
    strict_engine.cycle([candidate], now)
    assert strict_engine.signals[-1].allowed is False

    # 2026-11-23: the same forecast built by the NBM fallback must clear the
    # fallback's own, stricter floor (0.97 by default) -- and nothing else
    # about the decision may change: with that floor lowered it is allowed.
    nbm_candidate = replace(candidate, forecast=replace(candidate.forecast, source="nbm"))
    nbm_settings = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": False,
        "paper_require_rapid_exit_book": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_max_order_notional": Decimal(10),
    }
    nbm_engine = PaperTradingEngine(Settings(**nbm_settings))
    nbm_engine.cycle([nbm_candidate], now)
    assert nbm_engine.signals[-1].allowed is False
    lenient_nbm_engine = PaperTradingEngine(
        Settings(**nbm_settings, paper_nbm_entry_min_probability=Decimal("0.80"))
    )
    lenient_nbm_engine.cycle([nbm_candidate], now)
    assert lenient_nbm_engine.signals[-1].allowed is True


def test_probabilistic_entry_lane_fires_despite_the_mandatory_monotonic_gate() -> None:
    """The 2026-09-01 case: paper_require_monotonic_confirmation defaults to
    True (closing the general forecast-only lane), but the reference trader
    keeps entering on an unsealed-but-unanimous forecast at 93-99c. Enabling
    this narrow, separately-capped lane must still admit that shape even
    with the mandatory gate on -- it is not the same lane being reopened.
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
            paper_require_monotonic_confirmation=True,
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


def _wide_book_probabilistic_candidate(now, bid=".955", ask=".965"):
    """Forecast-confirmed, unsealed, on a thin overnight book.

    At the default quote the spread is inside the entry gate but the fast-flip
    depth/queue checks fail the way a quiet overnight book does -- what the
    book-speed waiver is for. A wider bid/ask exercises the per-lane spread
    ceiling instead.
    """

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    return replace(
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


def _forecast_yes_candidate(
    now: datetime, bid: str, ask: str, *, observed_maximum: int = 20
) -> PaperCandidate:
    """A forecast (unsealed) position on the "Yes" side of "23C or below".

    Nothing about the reading seals it -- the day's maximum can still climb
    past 23C -- so it can only enter through the probabilistic lane, which is
    exactly the population the weather-driven exit governs.
    """

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    book = LocalOrderBook("yes")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "yes",
            "bids": [{"price": bid, "size": "20"}],
            "asks": [{"price": ask, "size": "20"}],
            "hash": f"yes-{bid}-{ask}",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(observed_maximum),
        latest_received_at=now,
    )
    return replace(
        candidate,
        outcome="Yes",
        token_id="yes",
        book=book,
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(20),) * 182,
            member_minima_celsius=(Decimal(12),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def _forecast_exit_settings(**overrides: object) -> Settings:
    base: dict[str, object] = dict(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_max_order_notional=Decimal(10),
        paper_exit_confirmation_seconds=3,
        paper_stop_loss_enabled=True,
        paper_stop_loss_price=Decimal("0.50"),
        paper_stop_loss_confirmation_seconds=10,
        # The 2026-09-06 "exit on the weather, not the price" mode these
        # tests document; production runs the 0.08 drawdown cap since
        # 2026-09-14 (see the test right below).
        paper_probabilistic_entry_max_drawdown=Decimal(0),
    )
    base.update(overrides)
    return Settings(**base)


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


def test_a_forecast_position_is_not_cut_by_price_while_the_weather_still_allows_it() -> None:
    """Beijing 2026-09-06: the 12-point drawdown stop cut a winning bet.

    Entry 0.904, exit 0.77 at -15.85%, while the observed maximum was 31C
    against a 32C strike -- the outcome was still perfectly reachable and the
    book itself still priced it around 0.745. `paper_probabilistic_entry_max_
    drawdown` now defaults to 0 so ordinary price swings no longer realise a
    loss on a live thesis; only the deep absolute floor remains.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1
    assert engine.signals[-1].probabilistic_entry is True

    # A 19-point slide -- far past the retired 12-point band -- with the
    # station reading unchanged and the outcome still reachable.
    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        engine.cycle([_forecast_yes_candidate(later, ".77", ".78")], later)

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_a_forecast_position_is_closed_once_the_reading_kills_the_outcome() -> None:
    """The replacement for the price stop: exit on the thermometer.

    Once the station has recorded a maximum above the strike, "23C or below"
    can never come back, so there is nothing left to hold for.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    # 25C recorded: the question is now unreachable, whatever the book says.
    later = now + timedelta(seconds=30)
    engine.cycle(
        [_forecast_yes_candidate(later, ".90", ".91", observed_maximum=25)], later
    )

    assert engine.account(later).open_positions == 0
    assert engine.closed_trades[-1].reason == "forecast_invalidated_exit"
    assert engine.closed_trades[-1].exit_price == Decimal("0.90")


def test_a_forecast_position_bridges_a_liquidity_crash_the_forecast_still_supports() -> None:
    """Shanghai 2026-09-06 (`4207539`, the 25C minimum-bucket "No"): entered
    at 0.80 on the probabilistic lane, the daily low sat at 26C the whole
    time -- never contradicting the bet -- yet a single thin, illiquid book
    crashed the bid to 0.24 and held it there for the full 45s confirmation
    window, a 52-second round trip to a near-total loss on pure order-book
    noise. `data_still_supports_entry` only ever protects a monotonic-
    confirmed entry, so a probabilistic entry had zero shield from this. The
    forecast-side counterpart must bridge it here: price crashes well past
    the absolute stop floor, but the ensemble the entry itself relied on
    still says the outcome is reachable.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    # Bid crashes to 0.20 -- well past the 0.50 absolute stop floor -- and
    # stays there past the 10s confirmation window. Station reading and
    # forecast are both unchanged from entry.
    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        engine.cycle([_forecast_yes_candidate(later, ".20", ".22")], later)

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_a_forecast_position_still_stops_out_once_the_forecast_itself_weakens() -> None:
    """The bridge above is not a blanket exemption: it only holds while the
    same ensemble that authorized entry still clears the lane's own
    confirmation bar (`paper_probabilistic_entry_min_probability`, 0.80
    default). If the forecast itself has since turned against the position
    -- even though the station reading has not yet made it outright
    impossible -- a crashed, sustained price still stops it out.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        weakened = replace(
            _forecast_yes_candidate(later, ".20", ".22"),
            forecast=EnsembleExtremeForecast(
                station_id="LFPB",
                local_date=date(2026, 8, 7),
                generated_at=later,
                # Only ~18% of members now stay at/under the 23C strike --
                # well below the 0.80 confirmation bar -- while the
                # station's own reading (observed_maximum stays at the
                # default 20C) still has not made the outcome impossible.
                member_maxima_celsius=(Decimal(20),) * 32 + (Decimal(25),) * 150,
                member_minima_celsius=(Decimal(12),) * 182,
                model_count=4,
                bias_celsius=Decimal("0.2"),
            ),
        )
        engine.cycle([weakened], later)

    assert engine.account(now).open_positions == 0
    assert engine.closed_trades[-1].reason == "stop_loss_protective_exit"


def test_probabilistic_lane_waives_book_speed_gates_like_the_reference_trader() -> None:
    """The reference trader holds thin, wide overnight books for up to an hour.

    With paper_require_rapid_exit_book on and a wide spread, the fast-flip book
    gate would reject this forecast-confidence entry. The book-gate waiver
    (default on) lets it through the same way the sealed hold-to-resolution
    lane does; turning the waiver off restores the rejection.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    base = dict(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_require_rapid_exit_book=True,
        paper_require_fast_exit_path=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_max_order_notional=Decimal(10),
    )

    waived = PaperTradingEngine(Settings(**base))
    waived.cycle([_wide_book_probabilistic_candidate(now)], now)
    assert waived.account(now).open_positions == 1
    assert waived.signals[-1].probabilistic_entry is True

    strict = PaperTradingEngine(
        Settings(**base, paper_probabilistic_entry_waive_book_gates=False)
    )
    strict.cycle([_wide_book_probabilistic_candidate(now)], now)
    assert strict.account(now).open_positions == 0
    assert "fast_exit_path_not_ready" in strict.signals[-1].reasons


def test_probabilistic_lane_tolerates_a_wider_spread_than_a_fast_flip_entry() -> None:
    """The reference trader's overnight fills sit on 3-5c books.

    A 4c spread trips paper_max_entry_spread (2c) and would reject a fast-flip
    entry, but the probabilistic lane -- held toward resolution, bounded by the
    per-lane drawdown stop -- accepts it up to paper_probabilistic_entry_max_spread.
    Setting that ceiling back to the fast-flip limit restores the rejection.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    base = dict(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_max_order_notional=Decimal(10),
    )

    wide = PaperTradingEngine(Settings(**base))
    wide.cycle([_wide_book_probabilistic_candidate(now, ".925", ".965")], now)
    assert wide.account(now).open_positions == 1
    assert wide.signals[-1].probabilistic_entry is True

    narrowed = PaperTradingEngine(
        Settings(**base, paper_probabilistic_entry_max_spread=Decimal("0.02"))
    )
    narrowed.cycle([_wide_book_probabilistic_candidate(now, ".925", ".965")], now)
    assert narrowed.account(now).open_positions == 0
    assert "spread_too_wide" in narrowed.signals[-1].reasons


def test_probabilistic_entry_takes_the_ask_instead_of_resting_a_maker_bid() -> None:
    """An authorised probabilistic signal on a thin book must not sit as a
    passive maker bid that expires unfilled -- the reference trader crosses
    the spread and holds. With the taker lane off it rests as an order; with
    it on (default) it opens a position immediately at the ask.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    base = dict(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_max_order_notional=Decimal(10),
        paper_fast_exit_min_probability=Decimal("0.999"),
    )
    # No 0.99 bid wall (bid at .95) so fast_exit_ready is false.
    cand = _wide_book_probabilistic_candidate(now, ".95", ".965")

    taker = PaperTradingEngine(Settings(**base, paper_forecast_flash_entry=True))
    taker.cycle([cand], now)
    assert taker.account(now).open_positions == 1
    assert taker.account(now).open_orders == 0
    assert taker.signals[-1].probabilistic_entry is True

    maker_only = PaperTradingEngine(
        Settings(
            **base,
            paper_probabilistic_entry_taker=False,
            paper_forecast_flash_entry=False,
        )
    )
    maker_only.cycle([cand], now)
    assert maker_only.account(now).open_positions == 0
    assert maker_only.account(now).open_orders == 1


def test_maximum_forecast_entry_stays_closed_before_local_midmorning() -> None:
    """A pre-dawn "highest temperature" forecast is a guess, not yet a fact.

    Madrid at 05:34 local produced exactly this: model_probability 0.997
    against a market pricing 0.26-0.29, i.e. the crowd betting heavily
    against the model. 1,074 matched reference buys on "highest" markets
    back this floor -- 01:00-07:00 local totals 9 entries combined, while
    10:00-16:00 each hold 80-180.
    """

    now = datetime(2026, 8, 30, 3, 30, tzinfo=UTC)  # 05:30 Europe/Madrid
    candidate = _candidate(now, ".26", ".29", bid_size="20", ask_size="20")
    candidate = replace(
        candidate,
        spec=candidate.spec.model_copy(update={"station_id": "LEMD", "timezone": "Europe/Madrid"}),
        represented=QuestionTemperatureRange(
            lower=Decimal(33), upper=Decimal(33), unit="C", kind="maximum"
        ),
        extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(16),
            latest_received_at=now - timedelta(minutes=5),
        ),
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(16),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=5),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LEMD",
            local_date=date(2026, 8, 30),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(10),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
    )
    engine = PaperTradingEngine(settings)
    engine.cycle([candidate], now)
    blocked = engine.signals[-1]
    assert blocked.allowed is False
    assert "ensemble_local_entry_window_not_open" in blocked.reasons

    # 15:30 Europe/Madrid: past both the general window (raised 10 -> 14
    # local 2026-09-08) and this exact-equality bucket's own, later floor
    # (15:00 local, see paper_probabilistic_entry_exact_bucket_min_local_
    # hour_maximum).
    later = now.replace(hour=13, minute=30)
    candidate_afternoon = replace(
        candidate,
        extrema=replace(candidate.extrema, latest_received_at=later - timedelta(minutes=5)),
        primary_extrema=replace(
            candidate.primary_extrema,
            latest_received_at=later,
            latest_observed_at=later - timedelta(minutes=5),
        ),
        forecast=replace(candidate.forecast, generated_at=later),
    )
    engine_afternoon = PaperTradingEngine(settings)
    engine_afternoon.cycle([candidate_afternoon], later)
    allowed = engine_afternoon.signals[-1]
    assert "ensemble_local_entry_window_not_open" not in allowed.reasons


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


def _first_mover_single_source_candidate(
    now: datetime, *, member_maxima: tuple[Decimal, ...] | None
) -> PaperCandidate:
    """The bounded first-mover single_source lane (the Austin KAUS shape): one
    fresh secondary crossing the 23C strike, primary present but not crossing.

    ``member_maxima`` is the ensemble's forecast for the day's high. None means
    no forecast at all. This lane's model_probability is a fixed 0.997, so the
    probability gate never depends on the forecast -- the sanity veto is the
    only thing that can weigh the ensemble here.
    """

    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    forecast = (
        None
        if member_maxima is None
        else EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=member_maxima,
            member_minima_celsius=(Decimal(10),) * len(member_maxima),
            model_count=4,
            bias_celsius=Decimal("0.2"),
        )
    )
    return replace(
        candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=forecast,
    )


def _first_mover_single_source_settings(**overrides: object) -> Settings:
    base: dict[str, object] = dict(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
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
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


_VETO_REASON = "ensemble_sanity_veto_uncorroborated_reading"


def test_ensemble_sanity_veto_blocks_a_single_source_reading_the_forecast_rejects() -> None:
    # Models put the day's high at 20C -> "23C or below" is what they expect,
    # so the NO thesis (it will exceed 23) is the unlikely one. The lone fresh
    # secondary claiming 25C is exactly the KAUS-style data error to withhold.
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(20),) * 182
    )
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert _VETO_REASON in signal.reasons
    assert signal.model_probability == Decimal("0.997")  # gate not the blocker
    assert engine.account(now).open_positions == 0


def test_ensemble_sanity_veto_stays_out_of_the_way_when_the_forecast_agrees() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(30),) * 182
    )
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.first_mover_tier == "single_source"
    assert signal.allowed is True


def test_ensemble_sanity_veto_does_nothing_without_a_forecast() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(now, member_maxima=None)
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.allowed is True


def test_ensemble_sanity_veto_can_be_disabled() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(20),) * 182
    )
    engine = PaperTradingEngine(
        _first_mover_single_source_settings(paper_forecast_sanity_veto_enabled=False)
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.allowed is True


def test_ensemble_sanity_veto_needs_a_thick_enough_ensemble_to_judge() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    # Only 10 members -- below paper_forecast_sanity_veto_min_members.
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(20),) * 10
    )
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.allowed is True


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


def test_probabilistic_entry_stays_blocked_when_market_disagrees_with_model() -> None:
    """The Madrid/Houston shape: model confident, market pricing the opposite.

    Madrid (0.31) and Houston (0.14) both cleared every other gate and were
    still wrong -- the market was already saying so. The floor exists
    precisely to keep a confident-but-mistaken forecast from buying into
    that disagreement again.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".28", ".30", bid_size="20", ask_size="20")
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
            paper_probabilistic_entry_min_ask_price=Decimal("0.70"),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0


def test_probabilistic_entry_allowed_at_reference_style_price() -> None:
    """The Denver shape: a real reference-trader trade at 0.77, closed at 0.99.

    This is the concrete evidence the 0.70 floor is calibrated against, not
    an arbitrary number -- a $1,050 buy at 0.77 that the reference trader
    actually made and closed for a full win.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".77", bid_size="20", ask_size="20")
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
            paper_probabilistic_entry_min_ask_price=Decimal("0.70"),
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1


def _forecast_candidate(now: datetime, market_id: str, station: str) -> PaperCandidate:
    base = _candidate(now, ".95", ".97", bid_size="20", ask_size="20")
    return replace(
        base,
        market=base.market.model_copy(update={"market_id": market_id}),
        spec=base.spec.model_copy(update={"market_id": market_id, "station_id": station}),
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(
            base.extrema,
            station_id=station,
            maximum_celsius=Decimal(23),
            latest_received_at=now - timedelta(minutes=58),
        ),
        primary_extrema=replace(
            base.extrema,
            station_id=station,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id=station,
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(30),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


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


def test_paused_market_update_blocks_entries_but_keeps_exit_management() -> None:
    """The operator pause (/pausar) on the WebSocket reactor path.

    The reactor is where most positions actually open, so gating `cycle` alone
    would have left the kill switch leaking entries between REST cycles. The
    exit half must keep running: walking away from open positions is more
    dangerous than holding them.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0)
    )

    paused = _candidate(now, ".94", ".95")
    engine.market_update(
        [paused],
        {paused.token_id: paused.book},
        now,
        allow_new_entries=False,
    )
    assert engine.account(now).open_orders == 0
    assert engine.account(now).open_positions == 0

    # Unpaused, the very same book does open a position -- proving the block
    # above came from the pause and not from the candidate being unattractive.
    engine.cycle([_candidate(now, ".94", ".95")], now)
    fill_time = now + timedelta(seconds=15)
    engine.cycle(
        [_candidate(fill_time, ".93", ".94")],
        fill_time,
        [MarketTrade("no", Decimal("0.94"), Decimal(20), "SELL", fill_time)],
    )
    assert engine.account(fill_time).open_positions == 1

    exit_time = fill_time + timedelta(seconds=5)
    exiting = _candidate(exit_time, ".99", "1.00", bid_size="20")
    engine.market_update(
        [exiting],
        {exiting.token_id: exiting.book},
        exit_time,
        allow_new_entries=False,
    )

    assert engine.account(exit_time).open_positions == 0
    assert engine.closed_trades[-1].exit_price == Decimal("0.99")


def _open_entry_order(engine: PaperTradingEngine) -> PaperOrder:
    """The single resting entry order, so a test never guesses its limit."""

    resting = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status in {"OPEN", "PARTIAL"}
    ]
    assert len(resting) == 1
    return resting[0]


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


def _one_sided_candidate(now: datetime, bid: str, *, bid_size: str = "200") -> PaperCandidate:
    """A sealed market where nobody is offering -- the reference trader's book.

    Buenos Aires 2026-09-04: the 05:00Z METAR put the day's minimum at 7C,
    sealing the "9C" bucket, and the book had no ask at all. The only way in is
    the bid we post.
    """

    candidate = _candidate(now, bid, "0.99")
    book = LocalOrderBook(candidate.token_id)
    book.apply(
        {
            "event_type": "book",
            "asset_id": candidate.token_id,
            "bids": [{"price": bid, "size": bid_size}],
            "asks": [],
            "hash": f"{bid}-none",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    return replace(candidate, book=book)


def test_sealed_market_without_an_ask_posts_a_bid_instead_of_refusing() -> None:
    """`reference_price` used to fall back to $1.00 when nobody was offering.

    That makes net edge, expected value and round-trip profit negative by
    construction, so a physically sealed outcome was rejected before anyone
    asked what price we would have been happy to bid.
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

    signal = engine.signals[-1]
    assert signal.sealed_maker_entry is True
    # The waiver has to reach `allowed`, not just the reasons list.
    assert signal.allowed is True
    assert signal.reasons == ()
    # Priced at the bid we would post, not at the $1.00 nobody is offering.
    assert signal.ask_price == Decimal("0.97")
    order = _open_entry_order(engine)
    assert order.limit_price == Decimal("0.97")


def test_sealed_maker_uses_the_fast_release_clock_too() -> None:
    """2026-09-11, explicit user request after measuring it: sealed_maker

    rests at the same 0.07%-fill-rate shape as first_mover (3 of 4,272
    historical orders), so it now shares the same short TTL and immediate
    aggressive-check instead of tying up cash for the general 300s/5s.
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

    signal = engine.signals[-1]
    assert signal.sealed_maker_entry is True
    order = _open_entry_order(engine)
    assert order.expires_at == now + timedelta(
        seconds=engine._settings.paper_first_mover_order_ttl_seconds
    )
    assert order.aggressive_after == now + timedelta(
        seconds=engine._settings.paper_first_mover_aggressive_after_seconds
    )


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


def test_a_sealed_outcome_takes_a_099_ask_instead_of_resting_a_doomed_bid() -> None:
    """A physically sealed outcome whose only offer is at 0.99 used to rest a
    maker bid one tick below it and expire unfilled (nobody sells a sealed
    winner cheap). Settlement at 1.00 has no exit fee, so taking the 0.99 ask
    and holding still clears a small positive edge -- and it actually fills.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

    signal = engine.signals[-1]
    assert signal.sealed_maker_entry is True
    assert signal.allowed is True
    (order,) = [o for o in engine.orders.values() if o.purpose == "ENTRY"]
    # Takes the visible 0.99 ask, not a 0.98 maker bid.
    assert order.limit_price == Decimal("0.99")
    # The one immediate-entry path allowed to price above paper_max_entry_price.
    assert order.max_entry_price == Decimal("0.99")
    # Aggressive from the first tick -- a taker, not a resting bid.
    assert order.aggressive_after == now
    # And it actually crosses: a position opens in the same cycle rather than
    # a bid sitting until maker_ttl_expired.
    assert engine.account(now).open_positions == 1


def test_the_sealed_settlement_taker_can_be_switched_off() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            paper_sealed_settlement_taker_enabled=False,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

    # Falls back to the resting maker bid below the ask.
    assert _open_entry_order(engine).limit_price == Decimal("0.98")


def test_the_sealed_settlement_taker_is_not_flipped_back_at_099() -> None:
    """The whole point of paying up to ~0.99 for an already-sealed outcome is
    to hold it for the 1.00 settlement (~+0.0095/share, no exit fee) instead
    of the usual ~0.99 flip. `_arm_exit_orders` used to post a competing GTC
    sell for every position regardless of lane, so the first buyer at
    entry + $0.001 (well under the true 1.00 payout) would take it and this
    lane's entire economic reason for reaching above paper_max_entry_price
    was thrown away. 2026-09-20, user-reported: "las apuestas que mete en 99
    las cierra en 99, las tiene que cerrar en 100"."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

    assert engine.account(now).open_positions == 1
    position = engine.positions["market-1"]
    assert position.sealed_settlement_entry is True
    assert position.exit_order_submitted_at is None


def test_any_near_par_entry_holds_for_settlement_not_just_the_taker_lane() -> None:
    """2026-09-21, user-reported (Tel Aviv): a plain two_source entry at
    0.983 -- not the sealed-settlement taker, just an ordinary fast/monotonic
    fill that happened to land close to par -- sold at 0.99 six seconds
    later for +$0.001. `_holds_for_settlement` generalizes the taker lane's
    fix to any position whose own entry price already sits at or above
    paper_fast_entry_floor, regardless of which lane produced it."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    position = PaperPosition(
        position_id="p1",
        market_id="market-1",
        token_id="no",
        title="Will the highest temperature in Tel Aviv be 27C or below on September 21?",
        city="Tel Aviv",
        target_date=date(2026, 9, 21),
        outcome="No",
        opened_at=now,
        shares=Decimal("0.16"),
        average_entry=Decimal("0.983"),
        cost_basis=Decimal("0.15728"),
        mark_price=Decimal("0.983"),
        unrealized_pnl=Decimal(0),
    )
    engine.positions[position.market_id] = position
    book = _one_sided_candidate(now, "0.99").book

    engine._arm_exit_orders({"no": book}, now)

    assert engine.positions["market-1"].exit_order_submitted_at is None


def test_the_sealed_settlement_taker_stays_open_even_with_a_099_buyer_present() -> None:
    """`_mark_and_exit` reads `position.exit_order_price` (a bare Pydantic
    default of 0.99) regardless of whether `_arm_exit_orders` ever ran, so
    skipping `_arm_exit_orders` alone is not enough -- `immediate_bid_ready`
    would still fire and liquidate the position the moment a book shows a
    full-depth 0.99 bid. Confirms that path is closed too."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            paper_exit_confirmation_seconds=3,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)
    position = engine.positions["market-1"]
    assert position.sealed_settlement_entry is True

    later = now + timedelta(seconds=10)
    engine.cycle(
        [_candidate(later, "0.99", "1.00", bid_size="100", ask_size="100")],
        later,
    )

    assert engine.account(later).open_positions == 1
    assert not engine.closed_trades


def test_the_sealed_settlement_taker_needs_the_settlement_round_trip_to_pay() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            # 0.99 -> settlement clears only ~0.0095; demand more than that.
            paper_sealed_settlement_min_net_edge=Decimal("0.02"),
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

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


def test_sealed_maker_bid_still_stops_at_the_round_trip_ceiling() -> None:
    """The round-trip against the 0.99 exit is what caps the bid, and it does.

    The ceiling is computed live (`_sealed_maker_ceiling`), not the flat
    0.985 `paper_max_entry_price` -- so a resting best bid between 0.985
    and true breakeven can still be matched/beaten, which is the point of
    making it dynamic.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.99")], now)

    signal = engine.signals[-1]
    ceiling = engine._sealed_maker_ceiling(
        signal.model_probability, engine._min_edge_for(signal.model_probability)
    )
    assert ceiling > Decimal("0.985")  # dynamic ceiling floats above the old flat cap
    resting = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status in {"OPEN", "PARTIAL"}
    ]
    assert all(order.limit_price <= ceiling for order in resting)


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


def test_sealed_maker_lane_can_be_switched_off() -> None:
    """The old refusal stays one setting away."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            paper_sealed_maker_entry_enabled=False,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.96")], now)

    assert engine.signals[-1].sealed_maker_entry is False
    assert not [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status in {"OPEN", "PARTIAL"}
    ]


def test_unsealed_market_without_an_ask_is_still_refused() -> None:
    """The lane opens on a physical seal only, never on a forecast."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0)
    )

    candidate = _one_sided_candidate(now, "0.96")
    # 20C leaves the "23C or below" question wide open, so nothing is sealed.
    unsealed = replace(candidate.extrema, maximum_celsius=Decimal(20))
    engine.cycle(
        [replace(candidate, extrema=unsealed, primary_extrema=unsealed)], now
    )

    assert engine.signals[-1].sealed_maker_entry is False


def _forecast_yes_band_candidate(
    now: datetime,
    bid: str,
    ask: str,
    *,
    running_minimum: int = 25,
    latest_temperature: int = 25,
    forecast: EnsembleExtremeForecast | None = "default",  # type: ignore[assignment]
) -> PaperCandidate:
    """A forecast (unsealed) "Yes" position on a two-sided band: "lowest
    between 25-26C". A band can never earn monotonic certainty --
    `yes_is_monotonically_certain` structurally requires the *other* bound to
    be None -- so it can only enter through the probabilistic lane, exactly
    the population `_band_reading_locked_by_reversal` governs.
    """

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    book = LocalOrderBook("yes")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "yes",
            "bids": [{"price": bid, "size": "20"}],
            "asks": [{"price": ask, "size": "20"}],
            "hash": f"yes-{bid}-{ask}",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    represented = QuestionTemperatureRange(Decimal(25), Decimal(26), "C", "minimum")
    extrema = replace(
        candidate.extrema,
        minimum_celsius=Decimal(running_minimum),
        latest_temperature_celsius=Decimal(latest_temperature),
        latest_received_at=now,
    )
    resolved_forecast = (
        EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(20),) * 182,
            member_minima_celsius=(Decimal(25),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        )
        if forecast == "default"
        else forecast
    )
    return replace(
        candidate,
        outcome="Yes",
        token_id="yes",
        book=book,
        represented=represented,
        extrema=extrema,
        primary_extrema=extrema,
        forecast=resolved_forecast,
    )


def test_a_band_position_bridges_a_liquidity_crash_once_the_reading_has_reversed() -> None:
    """Miami 2026-09-06 (`4209342`, "lowest between 76-77F" Yes): the
    overnight low locked at 77F for five straight hours, then the day warmed
    straight through the 90s -- physically final -- yet the price-based stop
    still fired at -$2.33 because the ensemble forecast had not caught up to
    a reality the station reading already proved. Neither
    `data_still_supports_entry` (monotonic certainty is structurally
    unreachable for a two-sided band) nor the forecast bridge (stale/
    unavailable here, on purpose, to isolate this exact path) can save it;
    only the station's own instantaneous reading -- now clearly past the
    band on the warm side -- can.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_band_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    # Bid crashes past the 0.50 floor and stays there past the 10s
    # confirmation window. The running minimum is unchanged (still 25C,
    # inside the band) but the current reading has since warmed well past
    # the band's own top -- the cold window is over. Forecast withheld this
    # cycle so only the band-reversal signal can bridge it.
    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        engine.cycle(
            [
                _forecast_yes_band_candidate(
                    later, ".20", ".22", latest_temperature=30, forecast=None
                )
            ],
            later,
        )

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_a_band_position_still_stops_out_while_the_cold_window_is_still_open() -> None:
    """The bridge above is conditional on an actual reversal, not a blanket
    exemption for every band: if the current reading has not yet warmed past
    the band (the cold window could still lower the minimum further) and the
    forecast is unavailable, a crashed, sustained price still stops it out.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_band_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        engine.cycle(
            [
                _forecast_yes_band_candidate(
                    later, ".20", ".22", latest_temperature=25, forecast=None
                )
            ],
            later,
        )

    assert engine.account(now).open_positions == 0
    assert engine.closed_trades[-1].reason == "stop_loss_protective_exit"


def test_exact_bucket_probabilistic_entry_waits_for_the_extreme_window() -> None:
    """Seoul, Beijing, Qingdao (x2), Moscow, London and Munich (2026-09-07)
    all lost the same way the day the probabilistic lane's capital was
    raised: an exact-equality bucket ("exactly N degrees") entered mid-
    morning/midday, well before the day's real extreme, on the lane's
    moderate 80% forecast bar -- a band only needs the day headed the right
    direction, but an exact bucket needs the extreme to land on one specific
    number. The general forecast-window gate (10:00 local for "maximum")
    was already open, so it alone cannot prevent this -- an exact bucket
    needs its own, later floor.
    """

    now = datetime(2026, 8, 7, 8, tzinfo=UTC)  # 10:00 in Paris
    candidate = _candidate(now, ".94", ".96")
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
    assert engine.account(now).open_orders == 0
    assert "exact_bucket_extreme_window_not_open" in engine.signals[-1].reasons

    # Past the exact-bucket floor (15:00 local for "maximum"), the identical
    # candidate (with fresh weather/forecast timestamps) is authorized.
    later = now + timedelta(hours=7)  # 17:00 in Paris
    fresh_extrema = replace(
        candidate.extrema, latest_received_at=later, latest_observed_at=later
    )
    later_candidate = replace(
        candidate,
        book=_candidate(later, ".94", ".96").book,
        extrema=fresh_extrema,
        primary_extrema=fresh_extrema,
        forecast=replace(candidate.forecast, generated_at=later),
    )
    engine.cycle([later_candidate], later)
    assert engine.account(later).open_orders == 1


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


def _bare_order(
    *,
    order_id: str,
    submitted_at: datetime,
    reference_score: Decimal,
    first_mover_tier: str = "none",
    status: str = "OPEN",
    limit_price: Decimal = Decimal("0.90"),
) -> PaperOrder:
    """A minimal resting ENTRY order, for testing `_preempt_for_better_signal`

    in isolation without needing a full candidate/book/signal fixture.
    """

    return PaperOrder(
        order_id=order_id,
        signal_id=f"signal-{order_id}",
        market_id=f"market-{order_id}",
        token_id=f"token-{order_id}",
        title="test market",
        city="Testville",
        target_date=submitted_at.date(),
        outcome="No",
        side="BUY",
        purpose="ENTRY",
        limit_price=limit_price,
        original_shares=Decimal(10),
        remaining_shares=Decimal(10),
        queue_ahead_shares=Decimal(0),
        submitted_at=submitted_at,
        expires_at=submitted_at + timedelta(seconds=300),
        status=status,  # type: ignore[arg-type]
        first_mover_tier=first_mover_tier,  # type: ignore[arg-type]
        reference_score=reference_score,
    )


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


def _exact_bucket_yes_candidate(now: datetime, latest_celsius: Decimal) -> PaperCandidate:
    """Munich 2026-09-12 shape: 'highest exactly 22C' Yes at 15:56 local with
    the station reading on the number, 94.8% of the ensemble agreeing."""

    candidate = _candidate(now, ".78", ".79", bid_size="20", ask_size="20")
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(22),
        minimum_celsius=Decimal(13),
        latest_temperature_celsius=latest_celsius,
        latest_received_at=now,
        latest_observed_at=now - timedelta(minutes=5),
    )
    return replace(
        candidate,
        token_id="yes",
        outcome="Yes",
        represented=QuestionTemperatureRange(
            lower=Decimal(22), upper=Decimal(22), unit="C", kind="maximum"
        ),
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(22),) * 173 + (Decimal(23),) * 9,
            member_minima_celsius=(Decimal(13),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def test_forecast_entry_waits_until_the_station_has_left_the_extreme() -> None:
    """Munich 2026-09-12: bought 'exactly 22C' Yes while the reading was 22C;
    it printed 23C 24 minutes later and the stake went to 0.001. Chicago the
    same afternoon: '86-87F' No at 14:42 local, still warming, max landed on
    87.1. The clock window was open; the thermometer said the extreme had not
    passed. Every forecast-only entry now waits for the reversal."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_extreme_reversal_enabled=True,
        # Exercises the reversal gate on the Munich shape, which the lane no
        # longer buys by default (2026-11-29).
        paper_probabilistic_exact_bucket_yes_enabled=True,
    )
    # 13:56Z = 15:56 in Europe/Paris, past the 15h exact-bucket hour floor.
    now = datetime(2026, 8, 7, 13, 56, tzinfo=UTC)

    engine = PaperTradingEngine(settings)
    engine.cycle([_exact_bucket_yes_candidate(now, Decimal(22))], now)
    assert engine.account(now).open_positions == 0
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons

    # A single cooler reading is not a reversal yet: the hold timer starts.
    engine.cycle([_exact_bucket_yes_candidate(now, Decimal(21))], now)
    assert engine.account(now).open_positions == 0
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons

    # Back on the number: the timer resets, so an old cool reading cannot count.
    later = now + timedelta(minutes=20)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(22))], later)
    later = later + timedelta(minutes=15)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert engine.account(later).open_positions == 0

    # 30 minutes clear of the extreme: the peak is behind us, the entry is allowed.
    later = later + timedelta(minutes=30)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert "extreme_not_yet_passed" not in engine.signals[-1].reasons
    assert engine.account(later).open_positions == 1


def test_reversal_gate_holds_no_bets_too_and_spares_sealed_entries() -> None:
    """Chicago/Atlanta/Warsaw 2026-09-12 were all No bets placed before the
    extreme formed; the gate is not about the side of the bet. A sealed
    (monotonic) entry rests on a recorded extreme and is never held."""

    now = datetime(2026, 8, 7, 13, 56, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_extreme_reversal_enabled=True,
    )
    no_bet = replace(_exact_bucket_yes_candidate(now, Decimal(22)), token_id="no", outcome="No")
    engine = PaperTradingEngine(settings)
    engine.cycle([no_bet], now)
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 0

    # Sealed: the running maximum (25C) already exceeds the "23C or below"
    # bucket in `_candidate`, a physical fact the gate must not second-guess.
    engine = PaperTradingEngine(settings)
    engine.cycle([_candidate(now, ".95", ".97")], now)
    assert "extreme_not_yet_passed" not in engine.signals[-1].reasons


def _threshold_no_candidate(
    now: datetime, recent: tuple[tuple[date, Decimal, Decimal], ...]
) -> PaperCandidate:
    """Panama 2026-09-12 shape: 'highest 33C or higher' No on a 98% ensemble,
    bought at 0.86 with the station at 31C mid-morning."""

    candidate = _candidate(now, ".85", ".86", bid_size="20", ask_size="20")
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(31),
        minimum_celsius=Decimal(26),
        latest_temperature_celsius=Decimal(31),
        latest_received_at=now,
        latest_observed_at=now - timedelta(minutes=5),
    )
    return replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(33), upper=None, unit="C", kind="maximum"
        ),
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal("30.6"),) * 178 + (Decimal(33),) * 4,
            member_minima_celsius=(Decimal(26),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
        recent_daily_extremes=recent,
    )


def test_no_bet_is_vetoed_when_the_station_hit_the_bin_this_week() -> None:
    """Panama 2026-09-12: the ensemble said 98% 'stays under 33C' while MPMG
    had printed 34C four days earlier. A forecast that confident against the
    station's own recent week does not earn a forecast-lane entry; only a
    sealed reading may take that side."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_recent_history_days=7,
    )
    now = datetime(2026, 8, 7, 16, tzinfo=UTC)
    week = tuple(
        (date(2026, 8, 6) - timedelta(days=i), Decimal(m), Decimal(26))
        for i, m in enumerate((31, 32, 31, 34, 32, 31, 30))
    )

    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, week)], now)
    assert engine.account(now).open_positions == 0
    assert "recent_history_contradicts_forecast" in engine.signals[-1].reasons

    # Same week without the 34C day: the veto has nothing to say.
    calm = tuple((d, Decimal(31), lo) for d, _, lo in week)
    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, calm)], now)
    assert "recent_history_contradicts_forecast" not in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 1

    # Only the configured window counts: the 34C day is the 4th newest, so a
    # 3-day window ignores it.
    engine = PaperTradingEngine(replace_settings(settings, paper_probabilistic_recent_history_days=3))
    engine.cycle([_threshold_no_candidate(now, week)], now)
    assert "recent_history_contradicts_forecast" not in engine.signals[-1].reasons


def replace_settings(settings: Settings, **overrides: object) -> Settings:
    return settings.model_copy(update=overrides)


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


def _minimum_no_candidate(
    now: datetime,
    members_min: tuple[Decimal, ...],
    observed_min: Decimal,
    *,
    bid: str = ".85",
    ask: str = ".86",
) -> PaperCandidate:
    """Warsaw 2026-09-13 shape: 'lowest 5C or below' No on a 99.7% ensemble."""

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(19),
        minimum_celsius=observed_min,
        latest_temperature_celsius=observed_min + Decimal(2),
        latest_received_at=now,
        latest_observed_at=now - timedelta(minutes=5),
    )
    return replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=None, upper=Decimal(5), unit="C", kind="minimum"
        ),
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(19),) * len(members_min),
            member_minima_celsius=members_min,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def test_forecast_lane_is_vetoed_once_observations_have_proven_the_ensemble_wrong() -> None:
    """Warsaw 2026-09-13: members said the minimum would be 11-13C, the
    airport already read 7C, and the lane still bought '5C or below' No at
    99.7%. Members the running minimum has already undercut cannot be right;
    past a quarter of them, the forecast is not tracking the day."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
    )
    now = datetime(2026, 8, 7, 4, tzinfo=UTC)  # 06:00 local, past the minimum hour floor
    warm_members = (Decimal(11),) * 90 + (Decimal(12),) * 60 + (Decimal(13),) * 32

    engine = PaperTradingEngine(settings)
    engine.cycle([_minimum_no_candidate(now, warm_members, Decimal(7))], now)
    assert "ensemble_off_track_vs_observations" in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 0

    # The same ensemble with the running minimum still above every member's
    # forecast (nothing beaten yet) is trusted.
    engine = PaperTradingEngine(settings)
    engine.cycle([_minimum_no_candidate(now, warm_members, Decimal(13))], now)
    assert "ensemble_off_track_vs_observations" not in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 1

    # A minority of members already beaten (10% said 9C, it is 7C) is normal
    # spread, not a broken forecast.
    mixed = (Decimal(6),) * 164 + (Decimal(9),) * 18
    engine = PaperTradingEngine(settings)
    engine.cycle([_minimum_no_candidate(now, mixed, Decimal(7))], now)
    assert "ensemble_off_track_vs_observations" not in engine.signals[-1].reasons


def _off_track_exit_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": False,
        "paper_require_rapid_exit_book": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_min_interval_seconds": 0,
    }
    base.update(overrides)
    return Settings(**base)


_WARM_MEMBERS = (Decimal(11),) * 90 + (Decimal(12),) * 60 + (Decimal(13),) * 32


def test_an_open_forecast_position_is_sold_once_observations_disprove_its_forecast() -> None:
    """Atlanta 2026-11-24: an hour after entry the station had beaten the
    members and the off-track check fired, but it only blocked new entries;
    the open No rode to settlement and lost the whole stake (-$10.24)."""

    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(_off_track_exit_settings())
    engine.cycle([_minimum_no_candidate(now, _WARM_MEMBERS, Decimal(13))], now)
    assert engine.account(now).open_positions == 1

    later = now + timedelta(minutes=5)
    engine.cycle(
        [_minimum_no_candidate(later, _WARM_MEMBERS, Decimal(7), bid=".78", ask=".80")], later
    )

    assert engine.account(later).open_positions == 0
    trade = engine.closed_trades[-1]
    assert trade.reason == "forecast_off_track_exit"
    assert trade.exit_price == Decimal(".78")


def test_the_off_track_exit_rests_at_its_floor_instead_of_dumping_into_an_air_pocket() -> None:
    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(_off_track_exit_settings())
    engine.cycle([_minimum_no_candidate(now, _WARM_MEMBERS, Decimal(13))], now)
    entry = engine.positions["market-1"].average_entry

    later = now + timedelta(minutes=5)
    engine.cycle(
        [_minimum_no_candidate(later, _WARM_MEMBERS, Decimal(7), bid=".30", ask=".80")], later
    )

    position = engine.positions["market-1"]
    assert position.exit_order_price == entry - Decimal("0.20")
    assert position.exit_status == "off_track_resting_at_floor"
    assert not engine.closed_trades


def test_the_off_track_exit_can_be_switched_off() -> None:
    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(
        _off_track_exit_settings(paper_probabilistic_off_track_exit_enabled=False)
    )
    engine.cycle([_minimum_no_candidate(now, _WARM_MEMBERS, Decimal(13))], now)
    later = now + timedelta(minutes=5)
    engine.cycle(
        [_minimum_no_candidate(later, _WARM_MEMBERS, Decimal(7), bid=".78", ask=".80")], later
    )
    assert engine.account(later).open_positions == 1


def test_an_off_track_forecast_only_threatens_outcomes_the_miss_can_hurt() -> None:
    """A day running colder than forecast can only help 'X or higher' No and
    'X or below' Yes on a minimum; every other shape may land in its losing
    region, so it leaves."""

    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(_off_track_exit_settings())
    base = _minimum_no_candidate(now, _WARM_MEMBERS, Decimal(7))

    def shape(lower: int | None, upper: int | None, outcome: str) -> PaperCandidate:
        return replace(
            base,
            outcome=outcome,
            represented=QuestionTemperatureRange(
                lower=None if lower is None else Decimal(lower),
                upper=None if upper is None else Decimal(upper),
                unit="C",
                kind="minimum",
            ),
        )

    assert engine._off_track_threatens_position(shape(None, 5, "No"))  # Warsaw
    assert engine._off_track_threatens_position(shape(4, 5, "No"))
    assert engine._off_track_threatens_position(shape(4, 5, "Yes"))
    assert not engine._off_track_threatens_position(shape(None, 5, "Yes"))
    assert not engine._off_track_threatens_position(shape(15, None, "No"))
    # A forecast still tracking the day threatens nothing.
    tracking = replace(shape(None, 5, "No"), extrema=replace(base.extrema, minimum_celsius=Decimal(13)))
    tracking = replace(tracking, primary_extrema=tracking.extrema)
    assert not engine._off_track_threatens_position(tracking)


def test_the_forecast_lane_no_longer_buys_yes_on_an_exact_bucket() -> None:
    """Madrid 2026-11-24: 'highest exactly 8C' Yes at 0.89, peak 77 minutes
    behind it, then a late warm front printed 9C. Exact-bucket Yes wins
    cents and loses the stake; the lane skips it unless re-enabled."""

    now = datetime(2026, 8, 7, 15, tzinfo=UTC)  # 17:00 in Paris
    candidate = _forecast_yes_candidate(now, ".88", ".89", observed_maximum=24)
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(24), upper=Decimal(24), unit="C", kind="maximum"
        ),
        forecast=replace(candidate.forecast, member_maxima_celsius=(Decimal(24),) * 182),
    )
    blocked = PaperTradingEngine(_forecast_exit_settings())
    blocked.cycle([candidate], now)
    assert "exact_bucket_yes_disabled" in blocked.signals[-1].reasons
    assert blocked.account(now).open_positions == 0
    assert blocked.account(now).open_orders == 0

    allowed = PaperTradingEngine(
        _forecast_exit_settings(paper_probabilistic_exact_bucket_yes_enabled=True)
    )
    allowed.cycle([candidate], now)
    assert "exact_bucket_yes_disabled" not in allowed.signals[-1].reasons


def test_reversal_before_the_afternoon_does_not_count_as_the_extreme_passing() -> None:
    """Seattle 2026-09-13: 55F overnight, 54F from dawn on, bought 'No 64-65F'
    at 10:09 local because the reading sat 1F under the running maximum for
    hours -- a morning plateau, with the afternoon peak still to come."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_extreme_reversal_enabled=True,
        paper_forecast_min_local_hour_maximum=10,
        paper_probabilistic_exact_bucket_yes_enabled=True,
    )
    # 08:09Z = 10:09 in Europe/Paris; reading 21C for 40 minutes under a 22C max.
    morning = datetime(2026, 8, 7, 7, 29, tzinfo=UTC)
    engine = PaperTradingEngine(settings)
    engine.cycle([_exact_bucket_yes_candidate(morning, Decimal(21))], morning)
    later = morning + timedelta(minutes=40)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons
    assert engine.account(later).open_positions == 0

    # The same 40-minute retreat after 14:00 local is the real thing.
    afternoon = datetime(2026, 8, 7, 12, 30, tzinfo=UTC)  # 14:30 local
    engine.cycle([_exact_bucket_yes_candidate(afternoon, Decimal(21))], afternoon)
    later = afternoon + timedelta(minutes=40)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert "extreme_not_yet_passed" not in engine.signals[-1].reasons
    assert engine.account(later).open_positions == 1


def test_no_bet_needs_the_forecast_centre_two_degrees_clear_of_the_bin() -> None:
    """Atlanta 84-85F (ensemble ~86), Chicago 86-87F (ensemble ~88), Munich
    exactly-22 (ensemble 22): every forecast-lane loss was a No on a bin the
    ensemble itself sat on or right next to. The median member extreme must
    clear the nearest bin edge by 2 degrees (market unit)."""

    now = datetime(2026, 8, 7, 16, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_probabilistic_entry_enabled=True,
    )
    calm = tuple((date(2026, 8, 6) - timedelta(days=i), Decimal(29), Decimal(26)) for i in range(7))

    # Threshold "33C or higher" No with the centre at 31.3: 1.7 away -> held.
    close = _threshold_no_candidate(now, calm)
    close = replace(close, forecast=replace(close.forecast, member_maxima_celsius=(Decimal("31.3"),) * 182))
    engine = PaperTradingEngine(settings)
    engine.cycle([close], now)
    assert "forecast_center_too_close_to_bin" in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 0

    # Centre at 30.6: 2.4 away -> fine.
    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, calm)], now)
    assert "forecast_center_too_close_to_bin" not in engine.signals[-1].reasons

    # Exact bucket "exactly 22C" No with the centre ON 22 -> held.
    on_bin = replace(
        _exact_bucket_yes_candidate(now, Decimal(19)), token_id="no", outcome="No"
    )
    engine = PaperTradingEngine(settings)
    engine.cycle([on_bin], now)
    assert "forecast_center_too_close_to_bin" in engine.signals[-1].reasons

    # The same exact bucket as a Yes is not judged by this gate.
    engine = PaperTradingEngine(settings)
    engine.cycle([_exact_bucket_yes_candidate(now, Decimal(19))], now)
    assert "forecast_center_too_close_to_bin" not in engine.signals[-1].reasons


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


def test_forecast_only_entry_must_clear_the_lanes_own_edge() -> None:
    """2026-11-23 review: at p >= 0.94 the general gate (0.5-2.5c) admitted a
    forecast-only entry, so paper_probabilistic_entry_min_net_edge never
    bound -- a 99.7% forecast bought at 0.975 for ~1.8c against the stake."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)

    def signal_at(ask: str):
        candidate = _candidate(now, str(Decimal(ask) - Decimal("0.02")), ask,
                               bid_size="20", ask_size="20")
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
                execution_mode="paper",
                paper_first_mover_primary_confirmation_seconds=0,
                paper_require_monotonic_confirmation=False,
                paper_require_rapid_exit_book=True,
                paper_probabilistic_entry_enabled=True,
                paper_probabilistic_entry_min_probability=Decimal("0.95"),
                paper_probabilistic_entry_min_net_edge=Decimal("0.02"),
                paper_probabilistic_entry_max_order_notional=Decimal(10),
            )
        )
        engine.cycle([candidate], now)
        return engine.signals[-1]

    thin = signal_at(".975")
    assert thin.model_probability > Decimal("0.99")
    assert thin.net_edge < Decimal("0.02")
    assert thin.allowed is False
    assert "probabilistic_net_edge_below_threshold" in thin.reasons

    wide = signal_at(".95")
    assert wide.net_edge >= Decimal("0.02")
    assert wide.allowed is True


def test_a_forecast_order_fills_on_the_lanes_own_bar() -> None:
    """2026-11-23 review: the taker sweep re-applied the general 0.94 floor,
    so a forecast order the lane approved at 82% was posted, never filled,
    and held its capital until TTL."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".67", ".70", bid_size="20", ask_size="20")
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
            member_maxima_celsius=(Decimal(24),) * 150 + (Decimal(26),) * 32,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)
    assert engine.signals[-1].allowed is True
    for seconds in (1, 2, 3):
        later = now + timedelta(seconds=seconds)
        engine.cycle([candidate], later)

    assert engine.account(now + timedelta(seconds=3)).open_positions == 1


def test_a_no_bet_without_recent_history_is_blocked_not_waved_through() -> None:
    """2026-11-23 review: with the history missing (right after a restart) the
    veto passed every No; it now fails closed, tolerating one missing day."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_recent_history_days=7,
    )
    now = datetime(2026, 8, 7, 16, tzinfo=UTC)
    calm = tuple(
        (date(2026, 8, 6) - timedelta(days=i), Decimal(31), Decimal(26)) for i in range(7)
    )

    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, ())], now)
    assert engine.account(now).open_positions == 0
    assert "recent_history_unavailable" in engine.signals[-1].reasons

    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, calm[:6])], now)  # one day missing
    assert "recent_history_unavailable" not in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 1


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
