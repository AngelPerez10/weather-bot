from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import (
    _candidate,
    _forecast_exit_settings,
    _forecast_yes_band_candidate,
    _one_sided_candidate,
    _strict_price_signal,
    _verified_contract,
)

from weather_trader.config import Settings
from weather_trader.market_data import MarketTrade
from weather_trader.paper import (
    PaperPosition,
    PaperTradingEngine,
)
from weather_trader.paper.models import PaperClosedTrade
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
)
from weather_trader.weather import EnsembleExtremeForecast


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
