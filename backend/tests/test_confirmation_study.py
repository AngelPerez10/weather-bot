"""Observable liquidity and final payout must stay separate from paper accounting."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from paper_engine_helpers import _candidate, _verified_contract

from weather_trader.analysis.confirmation_study import ConfirmationStudy
from weather_trader.analysis.race_log import Crossing, RaceMarket
from weather_trader.config import Settings
from weather_trader.discovery.gamma import MarketResolution
from weather_trader.paper import PaperTradingEngine

NOW = datetime(2026, 8, 7, 20, tzinfo=UTC)


def _snapshot(at, ask=".95", *, size="50"):
    candidate = _verified_contract(_candidate(at, ".94", ask, ask_size=size))
    book = candidate.book
    book.validated_at_ms = book.received_at_ms = int(at.timestamp() * 1000)
    return candidate


def _cross():
    candidate = _snapshot(NOW)
    market = RaceMarket(
        "market-1",
        candidate.market.question,
        "LFPB",
        candidate.represented,
        "yes",
        "no",
        True,
    )
    return Crossing(market, "No", NOW - timedelta(minutes=2), NOW, NOW, "noaa_aviation_weather")


@pytest.fixture
async def study(tmp_path):
    comparison = ConfirmationStudy(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=20,
            paper_require_contractual_seal=True,
            paper_taker_simulation_latency_ms=250,
            paper_limit_open_daily_risk=True,
            paper_bankroll=D(1000),
            paper_daily_loss_fraction=D(".015"),
        ),
        tmp_path / "comparison.sqlite3",
    )
    await comparison.restore(NOW)
    return comparison


def _start(study, first):
    study.start(_cross(), "a" * 64, first)


def _result(yes, no, *, resolved=True, closed=True):
    return MarketResolution(
        "market-1",
        closed,
        {"yes": D(yes), "no": D(no)},
        resolved,
        NOW + timedelta(days=1),
    )


@pytest.mark.parametrize("win", [True, False])
async def test_realistic_matched_trials_and_only_final_payout(study, win):
    candidate = _snapshot(NOW)
    _start(study, candidate)
    _start(study, candidate)
    assert len(study.rows) == 4
    initial = study.rows[("market-1", 0)]
    assert initial.state == "submitted", initial.reason
    study.advance(NOW + timedelta(milliseconds=249), lambda _: candidate)
    assert initial.shares == 0
    later = NOW + timedelta(milliseconds=250)
    study.advance(later, lambda _: _snapshot(later))
    assert initial.state == "filled", initial.reason
    assert D(0) < initial.cost <= D(10)
    assert initial.fees > 0
    assert initial.pnl is None
    for delay in (2, 5, 20):
        when = NOW + timedelta(seconds=delay)
        study.advance(when, lambda _, instant=when: _snapshot(instant, ".999"))
        assert study.rows[("market-1", delay)].reason == "price_outside_limit"
    for result in (
        _result(".001", ".999"),
        _result(0, 1, resolved=False),
        _result(0, 1, closed=False),
    ):
        study.settle(result)
        assert initial.pnl is None
    assert study.unresolved() == {"market-1"}
    study.settle(_result(0, 1) if win else _result(1, 0))
    study.settle(_result(1, 0) if win else _result(0, 1))
    assert initial.pnl == (initial.shares if win else 0) - initial.cost
    assert study.summary()[0]["wins"] == int(win)
    assert study.summary()[0]["losses"] == int(not win)
    assert study.summary()[1]["net"] is None
    assert not study.unresolved()


async def test_reprice_reversal_wrong_token_and_expired_timers_never_backfill(study):
    _start(study, _snapshot(NOW))
    later = NOW + timedelta(milliseconds=250)
    study.advance(later, lambda _: _snapshot(later, ".97"))
    assert study.rows[("market-1", 0)].state == "missed"
    when = NOW + timedelta(seconds=2)
    study.advance(when, lambda _: _snapshot(when))
    assert study.rows[("market-1", 2)].state == "submitted"
    later = when + timedelta(milliseconds=250)
    study.advance(later, lambda _: replace(_snapshot(later), primary_extrema=None))
    assert study.rows[("market-1", 2)].reason == "contractual_seal_required"
    when = NOW + timedelta(seconds=5)
    study.advance(when, lambda _: replace(_snapshot(when), token_id="yes"))
    assert study.rows[("market-1", 5)].reason == "contract_changed"
    study.advance(NOW + timedelta(seconds=22), lambda _: _snapshot(NOW))
    assert study.rows[("market-1", 20)].reason == "late_sample"
    assert not study.pending
    assert all(item.pnl is None for item in study.rows.values())


async def test_a_stale_or_unconfirmed_execution_cannot_fill(study):
    initial = _snapshot(NOW)
    _start(study, initial)
    study.advance(NOW + timedelta(milliseconds=250), lambda _: initial)
    assert study.rows[("market-1", 0)].state == "submitted"
    later = NOW + timedelta(seconds=2)
    study.advance(later, lambda _: _snapshot(later, size="1"))
    assert study.rows[("market-1", 2)].reason == "below_lot"
    study.advance(NOW + timedelta(seconds=5), lambda _: initial)
    assert study.rows[("market-1", 5)].reason == "stale_book"
    assert not study.unresolved()


async def test_ledger_survives_restart_and_never_changes_main_ledger(tmp_path):
    settings = Settings(
        execution_mode="paper",
        paper_taker_simulation_latency_ms=250,
        paper_first_mover_primary_confirmation_seconds=20,
    )
    main = PaperTradingEngine(settings)
    path = tmp_path / "comparison.sqlite3"
    study = ConfirmationStudy(settings, path)
    await study.restore(NOW)
    _start(study, _snapshot(NOW))
    later = NOW + timedelta(milliseconds=250)
    study.advance(later, lambda _: _snapshot(later))
    await study.flush()
    again = ConfirmationStudy(settings, path)
    await again.restore(later)
    assert again.unresolved() == {"market-1"}
    assert not again.pending
    assert sum(t.reason == "restart" for t in again.rows.values()) == 3
    assert settings.paper_first_mover_primary_confirmation_seconds == 20
    again.settle(_result(1, 0))
    await again.flush()
    after = ConfirmationStudy(settings, path)
    await after.restore(later)
    assert after.summary()[0]["losses"] == 1
    assert main.account(NOW).cash == settings.paper_bankroll
    assert not main.orders and not main.positions and not main.closed_trades


async def test_damaged_ledger_disables_only_experiment(tmp_path):
    path = tmp_path / "broken.sqlite3"
    path.write_bytes(b"invalid database")
    study = ConfirmationStudy(Settings(), path)
    await study.restore(NOW)
    assert study.error and not study.ready
    _start(study, _snapshot(NOW))
    await study.flush()
    assert path.read_bytes() == b"invalid database"
    assert not study.rows
