from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from paper_engine_helpers import _candidate, _other_contract, _verified_contract

from weather_trader.config import Settings
from weather_trader.paper import PaperTradingEngine
from weather_trader.paper.models import PaperClosedTrade

NOW = datetime(2026, 8, 7, 20, tzinfo=UTC)


def _engine(**options):
    return PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_bankroll=D(1000),
            paper_deploy_limit=D(1000),
            paper_limit_open_daily_risk=True,
            paper_daily_loss_fraction=D(".015"),
            paper_max_order_notional=D(80),
            paper_max_city_notional=D(80),
            paper_require_contractual_seal=True,
            paper_taker_simulation_latency_ms=250,
            paper_first_mover_primary_confirmation_seconds=0,
            **options,
        )
    )


def _closed(pnl: str, at: datetime = NOW):
    return PaperClosedTrade(
        trade_id="closed",
        market_id="other",
        title="Other",
        city="London",
        target_date=at.date(),
        outcome="No",
        entry_average=D(".95"),
        exit_price=D(0),
        shares=D(10),
        pnl=D(pnl),
        closed_at=at,
        reason="settlement",
    )


def test_remaining_risk_counts_losses_but_profit_never_raises_the_limit():
    engine = _engine()
    engine.closed_trades.extend([_closed("-5"), _closed("-20", NOW - timedelta(days=1))])
    risk = engine.risk_snapshot(NOW)
    assert risk.daily_limit == 15
    assert risk.remaining == 10
    engine.closed_trades.append(_closed("50"))
    assert engine.risk_snapshot(NOW).remaining == 15


def test_daily_pnl_cache_handles_same_length_restore_and_local_midnight():
    engine = _engine()
    midnight = datetime(2026, 8, 8, 6, tzinfo=UTC)
    before = midnight - timedelta(seconds=1)
    engine.closed_trades.append(_closed("-7", before))
    assert engine.risk_snapshot(before).remaining == 8
    assert engine.risk_snapshot(before).remaining == 8
    engine.closed_trades[0] = _closed("-3", before)
    assert engine.risk_snapshot(before).remaining == 12
    assert engine.risk_snapshot(midnight).remaining == 15


def test_competing_buys_share_one_ceiling_and_a_fill_replaces_its_own_reservation():
    engine = _engine()
    candidate = _verified_contract(_candidate(NOW, ".94", ".95", ask_size="100"))
    engine.cycle([candidate], NOW)
    reserved = engine.risk_snapshot(NOW)
    assert 0 < reserved.reserved_buys <= 15
    assert reserved.remaining + reserved.reserved_buys == 15
    other = replace(
        candidate,
        market=candidate.market.model_copy(update={"market_id": "market-2"}),
        spec=candidate.spec.model_copy(update={"market_id": "market-2"}),
    )
    assert engine._entry_order(other, engine._signal(other, NOW), NOW) is None
    later = NOW + timedelta(milliseconds=250)
    candidate = _verified_contract(_candidate(later, ".94", ".95", ask_size="100"))
    engine.cycle([candidate], later, evaluate_entries=False)
    risk = engine.risk_snapshot(later)
    assert risk.open_cost > 0
    assert risk.reserved_buys == 0
    assert risk.remaining + risk.open_cost == 15
    assert engine.risk_snapshot(later + timedelta(days=1)).open_cost == risk.open_cost


def test_loss_between_submission_and_execution_releases_the_order():
    engine = _engine()
    candidate = _verified_contract(_candidate(NOW, ".94", ".95", ask_size="50"))
    engine.cycle([candidate], NOW)
    assert engine.risk_snapshot(NOW).reserved_buys > 0
    engine.closed_trades.append(_closed("-15"))
    later = NOW + timedelta(milliseconds=250)
    assert "daily_risk_committed" in engine._signal(candidate, later).reasons
    engine.cycle([candidate], later, evaluate_entries=False)
    assert next(iter(engine.orders.values())).cancel_reason == "daily_risk_committed"
    assert engine.account(later).open_positions == 0
    assert engine.risk_snapshot(later).remaining == 0


def test_seven_dollars_free_cannot_be_reported_as_an_approved_ten_dollar_order():
    engine = _engine()
    engine.closed_trades.append(_closed("-8"))
    candidate = _verified_contract(_candidate(NOW, ".94", ".95", ask_size="100"))
    assert engine.risk_snapshot(NOW).remaining == 7
    signal = engine._signal(candidate, NOW)
    assert not signal.allowed
    assert "daily_risk_below_minimum" in signal.reasons
    assert signal.entry_budget == 7 and signal.entry_minimum_cost == 10
    _, decisions = engine.cycle([candidate], NOW)
    assert not decisions[0].allowed and "daily_risk_below_minimum" in decisions[0].reasons
    assert not engine.orders


def _markets(at, count):
    base = _verified_contract(_candidate(at, ".94", ".95", ask_size="100"))
    return [_other_contract(base, f"test-{i}", f"test-{i}") for i in range(count)]


def test_three_fee_inclusive_orders_fit_and_fourth_reports_the_actual_margin():
    engine = _engine(paper_daily_risk_slots=3, paper_min_order_notional=D(5))
    _, signals = engine.cycle(_markets(NOW, 4), NOW)
    risk = engine.risk_snapshot(NOW)
    assert risk.per_order_limit == 5 and risk.daily_limit == 15
    assert len(engine.orders) == sum(s.allowed for s in signals) == 3
    assert all(D("4.99") <= engine._reserved_cost(o) <= 5 for o in engine.orders.values())
    assert D("14.99") <= risk.reserved_buys <= 15
    (rejected,) = [s for s in signals if not s.allowed]
    assert rejected.entry_block == "daily_risk_below_minimum"
    assert rejected.entry_budget == risk.remaining
    assert rejected.entry_minimum_cost == 5

    later = NOW + timedelta(milliseconds=250)
    engine.cycle(_markets(later, 4), later, evaluate_entries=False)
    assert len(engine.positions) == 3
    assert all(p.cost_basis <= 5 and p.entry_fees > 0 for p in engine.positions.values())
    filled = engine.risk_snapshot(later)
    # The reservation covers an adverse price move up to the limit. At the
    # observed .95 ask the unspent portion must become available again.
    assert filled.reserved_buys == 0 and filled.open_cost < risk.reserved_buys
    assert D("14.49") <= filled.open_cost < D("14.50")
    assert filled.open_cost + filled.remaining == 15


def test_larger_clob_lot_does_not_bypass_the_ticket_cap():
    engine = _engine(paper_daily_risk_slots=3, paper_min_order_notional=D(5))
    deep = _verified_contract(_candidate(NOW, ".94", ".95", bid_size="100", ask_size="100"))
    candidate = replace(deep, min_order_size=D(10))
    _, signals = engine.cycle([candidate], NOW)
    assert signals[0].entry_block == "order_risk_below_minimum", signals[0].reasons
    assert signals[0].entry_minimum_cost > D("9.50")
    assert signals[0].entry_budget == 5
    assert not signals[0].allowed and not engine.orders


def test_seven_dollars_can_fund_one_smaller_order_but_not_a_second():
    engine = _engine(paper_daily_risk_slots=3, paper_min_order_notional=D(5))
    engine.closed_trades.append(_closed("-8"))
    _, signals = engine.cycle(_markets(NOW, 2), NOW)
    assert sum(s.allowed for s in signals) == len(engine.orders) == 1
    assert signals[1].entry_block == "daily_risk_below_minimum"
    assert D("2.00") <= signals[1].entry_budget < D("2.01")
    assert signals[1].entry_minimum_cost == 5


def test_portfolio_limits_and_duplicates_do_not_leave_silent_approvals():
    engine = _engine(
        paper_daily_risk_slots=3, paper_min_order_notional=D(5), paper_max_open_markets=1
    )
    first, second = _markets(NOW, 2)
    _, signals = engine.cycle([first, first, second], NOW)
    assert [s.entry_block for s in signals] == [None, "market_already_entered", "open_market_limit"]
    assert sum(s.allowed for s in signals) == len(engine.orders) == 1


def test_restored_order_exceeding_the_new_per_order_cap_is_cancelled_before_fill():
    original = _engine()
    original.cycle(_markets(NOW, 1), NOW)
    engine = _engine(paper_daily_risk_slots=3, paper_min_order_notional=D(5))
    for order in original.orders.values():
        engine.orders[order.order_id] = order
    later = NOW + timedelta(milliseconds=250)
    engine.cycle(_markets(later, 1), later, evaluate_entries=False)
    assert not engine.positions and engine.risk_snapshot(later).remaining == 15
    assert next(iter(engine.orders.values())).cancel_reason == "order_risk_limit"
