"""Time-capped safety net for a sealed hold that never flipped to 0.99.

A held sealed outcome normally rides to settlement at 1.00 and the price-based
stop-loss stays disabled while the station reading still supports the seal.
The gap this closes: a seal that has quietly lapsed (a fresh cycle no longer
confirms it) but whose bid has not fallen to the stop-loss threshold would
otherwise sit unbounded. Past ``paper_hold_to_resolution_max_hold_seconds`` we
take the live bid instead.
"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import _candidate

from weather_trader.config import Settings
from weather_trader.paper import PaperPosition, PaperTradingEngine


def _engine(**overrides) -> PaperTradingEngine:
    base = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_stop_loss_enabled": True,
        "paper_stop_loss_price": Decimal("0.05"),  # bid stays well above this
        "paper_stop_loss_confirmation_seconds": 10,
        "paper_exit_confirmation_seconds": 3,
        "paper_hold_to_resolution_max_hold_seconds": 9000,
    }
    base.update(overrides)
    return PaperTradingEngine(Settings(**base))


def _seed_position(engine: PaperTradingEngine, opened_at: datetime, *, tier="two_source"):
    engine.positions["market-1"] = PaperPosition(
        position_id="p1",
        market_id="market-1",
        token_id="no",
        title="Will the highest temperature in Paris be 23°C or below on August 7?",
        city="Paris",
        target_date=date(2026, 8, 7),
        outcome="No",
        opened_at=opened_at,
        shares=Decimal(20),
        average_entry=Decimal("0.90"),
        cost_basis=Decimal(18),
        mark_price=Decimal("0.85"),
        unrealized_pnl=Decimal(-1),
        first_mover_tier=tier,
        confirming_sources=("synoptic_data", "twc_currents_on_demand"),
    )


def _cycle(engine: PaperTradingEngine, now: datetime, *, max_c: Decimal, bid="0.84", ask="0.86"):
    cand = _candidate(now, bid, ask, bid_size="50", ask_size="20")
    cand = replace(
        cand,
        extrema=replace(cand.extrema, maximum_celsius=max_c),
        primary_extrema=replace(cand.primary_extrema, maximum_celsius=max_c),
    )
    engine.market_update([cand], {cand.token_id: cand.book}, now)


def test_lapsed_seal_past_cap_exits_at_the_live_bid() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = _engine()
    _seed_position(engine, now - timedelta(seconds=9100))  # already past 2.5h

    # Fresh cycle: max only 20C, so "23C or below = No" is no longer sealed,
    # yet the bid (0.84) is nowhere near the 0.05 stop-loss threshold.
    _cycle(engine, now, max_c=Decimal(20), bid="0.84")

    assert engine.account(now).open_positions == 0
    trade = engine.closed_trades[-1]
    assert trade.reason == "hold_to_resolution_seal_lapsed_exit"
    assert trade.exit_price == Decimal("0.84")


def test_still_sealed_past_cap_keeps_holding() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = _engine()
    _seed_position(engine, now - timedelta(seconds=9100))

    # Past the cap, but the station reading still supports the seal (max 30C):
    # a certain win must not be dumped just because a clock elapsed.
    _cycle(engine, now, max_c=Decimal(30), bid="0.84")

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_lapsed_seal_within_cap_is_not_force_exited() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = _engine()
    _seed_position(engine, now - timedelta(seconds=100))  # well within 2.5h

    # Seal lapsed, but the bid is above the stop-loss threshold and the hold
    # cap has not been reached -> position rides on (normal behaviour).
    _cycle(engine, now, max_c=Decimal(20), bid="0.84")

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_hold_cap_zero_disables_the_time_exit() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = _engine(paper_hold_to_resolution_max_hold_seconds=0)
    _seed_position(engine, now - timedelta(seconds=9100))

    _cycle(engine, now, max_c=Decimal(20), bid="0.84")

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_forecast_only_position_is_not_touched_by_the_seal_cap() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = _engine()
    _seed_position(engine, now - timedelta(seconds=9100), tier="none")
    engine.positions["market-1"] = engine.positions["market-1"].model_copy(
        update={"confirming_sources": ()}
    )

    _cycle(engine, now, max_c=Decimal(20), bid="0.84")

    # entered_on_seal is False -> the seal cap must not apply.
    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades
