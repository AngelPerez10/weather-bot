import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from weather_trader.analysis.decision_journal import PaperDecisionJournal
from weather_trader.api.app import create_app
from weather_trader.config import Settings
from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.market_data.fees import (
    WEATHER_FEE_CHANGE_AT,
    parse_taker_fee_rate,
    weather_taker_rate_at,
)
from weather_trader.paper.engine import PaperTradingEngine
from weather_trader.paper.models import PaperOrder
from weather_trader.risk.temperature_exposure import TemperatureExposure, worst_temperature_loss
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.signals.temperature_market import QuestionTemperatureRange


async def test_empty_bootstrap_does_not_start_book_reconciliation_clock(tmp_path) -> None:
    runtime = DiscoveryRuntime(Settings(
        execution_mode="paper", database_enabled=False,
        paper_checkpoint_path=str(tmp_path / "paper-state.json"),
    ), create_app().state.read_model)
    try:
        await runtime.paper_cycle()
        assert runtime._book_reconciled_at is None
    finally:
        await runtime._close_clients()


async def test_paper_contribution_preserves_losses_and_only_applies_once(tmp_path) -> None:
    path = tmp_path / "paper-state.json"
    settings = Settings(
        execution_mode="paper", database_enabled=False, paper_checkpoint_path=str(path),
        paper_bankroll=Decimal(1000), paper_bankroll_top_up_from=Decimal(300),
        paper_deploy_limit=Decimal(1000), paper_reserve=Decimal(20),
        paper_daily_loss_fraction=Decimal("0.015"), paper_station_day_loss_fraction=Decimal("0.03"),
    )
    runtime = DiscoveryRuntime(settings, create_app().state.read_model)
    try:
        await runtime._restore_paper()
        assert runtime._paper.account().available_to_deploy == Decimal(980)
        path.write_text(json.dumps({
            "account": {"starting_bankroll": "300"},
            "cash": "296.755828530855", "realized_pnl": "-3.244171469145",
            "high_water_realized_profit": "9.529754635006", "wins": 15, "losses": 2,
        }))
        for _ in range(2):
            await runtime._restore_paper()
            assert runtime._paper_entry_block_reason() is None
            account = runtime._paper.account()
            assert account.starting_bankroll == Decimal(1000)
            assert account.cash == Decimal("996.755828530855")
            assert account.available_to_deploy == Decimal("976.755828530855")
            assert account.realized_pnl == Decimal("-3.244171469145")
            assert account.high_water_realized_profit == Decimal("9.529754635006")
            assert (account.wins, account.losses) == (15, 2)
            saved = json.loads(path.read_text())
            assert saved["account"]["starting_bankroll"] == "1000"
            assert saved["cash"] == "996.755828530855"
        backup = json.loads(path.with_suffix(".json.previous").read_text())
        assert backup["account"]["starting_bankroll"] == "300"
        assert runtime.execution_readiness()["paper_profile"]["starting_bankroll"] == "1000"
    finally:
        await runtime._close_clients()


@pytest.mark.parametrize("account", [None, {}, {"starting_bankroll": "500"}])
async def test_ambiguous_paper_contribution_pauses_without_overwriting(tmp_path, account) -> None:
    path = tmp_path / "paper-state.json"
    original = json.dumps({
        "account": account, "cash": "250", "realized_pnl": "-50",
        "high_water_realized_profit": "0", "wins": 0, "losses": 1,
    })
    path.write_text(original)
    runtime = DiscoveryRuntime(Settings(
        execution_mode="paper", database_enabled=False, paper_checkpoint_path=str(path),
        paper_bankroll=Decimal(1000), paper_bankroll_top_up_from=Decimal(300),
    ), create_app().state.read_model)
    try:
        await runtime._restore_paper()
        assert runtime._paper_entry_block_reason() == "paper_restore_unhealthy"
        await runtime._save_local_paper_checkpoint(runtime._paper_checkpoint_payload())
        assert path.read_text() == original
    finally:
        await runtime._close_clients()


def test_maker_trade_through_the_limit_only_proves_its_printed_size() -> None:
    now = datetime(2026, 11, 19, 22, tzinfo=UTC)
    engine = PaperTradingEngine(Settings())
    order = PaperOrder(
        order_id="o", signal_id="s", market_id="m", token_id="t", title="Test",
        city="Test", target_date=now.date(), outcome="No", side="BUY", purpose="ENTRY",
        limit_price=Decimal("0.95"), original_shares=Decimal(20), remaining_shares=Decimal(20),
        queue_ahead_shares=Decimal(10), submitted_at=now, expires_at=now + timedelta(seconds=30),
    )
    engine.orders[order.order_id] = order
    trade = MarketTrade("t", Decimal("0.94"), Decimal(1), "SELL", now + timedelta(seconds=1))
    engine._process_orders({"t": LocalOrderBook("t", synchronized=True)}, trade.traded_at, [trade])
    assert engine.orders["o"].status == "PARTIAL"
    assert engine.orders["o"].remaining_shares == Decimal(19)
    assert engine.positions["m"].shares == Decimal(1)


def test_taker_waits_for_a_fresh_quote_and_cannot_reuse_consumed_depth() -> None:
    now = datetime(2026, 11, 19, 22, tzinfo=UTC)
    ready_at = now + timedelta(milliseconds=250)
    engine = PaperTradingEngine(Settings(paper_taker_simulation_latency_ms=250))
    engine.orders["o"] = PaperOrder(
        order_id="o", signal_id="s", market_id="m", token_id="t", title="Test",
        city="Test", target_date=now.date(), outcome="No", side="BUY", purpose="ENTRY",
        limit_price=Decimal("0.90"), max_entry_price=Decimal("0.90"),
        original_shares=Decimal(4), remaining_shares=Decimal(4), queue_ahead_shares=Decimal(0),
        submitted_at=now, expires_at=now + timedelta(seconds=10), aggressive_after=ready_at,
        taker_fee_rate=Decimal("0.01"), taker_only=True,
    )
    book = LocalOrderBook(
        "t", synchronized=True, asks={Decimal("0.90"): Decimal(2), Decimal("0.91"): Decimal(10)},
        timestamp_ms=int(now.timestamp() * 1000),
    )
    engine._process_orders({"t": book}, ready_at, [])
    assert "m" not in engine.positions

    book.validated_at_ms = int(ready_at.timestamp() * 1000)
    engine._process_orders({"t": book}, ready_at, [])
    assert engine.positions["m"].shares == Decimal(2)
    assert engine.positions["m"].entry_fees == Decimal("0.0018")

    book.asks[Decimal("0.91")] = Decimal(20)
    engine._process_orders({"t": book}, ready_at + timedelta(milliseconds=100), [])
    assert engine.orders["o"].remaining_shares == Decimal(2)
    book.asks[Decimal("0.90")] = Decimal(3)
    engine._process_orders({"t": book}, ready_at + timedelta(milliseconds=200), [])
    assert engine.positions["m"].shares == Decimal(3)


def test_market_fee_and_historical_default_are_distinct() -> None:
    assert parse_taker_fee_rate({"feesEnabled": False}) == 0
    assert parse_taker_fee_rate({"feeSchedule": {"exponent": 1, "rate": "0.021"}}) == Decimal("0.021")
    assert parse_taker_fee_rate({"feeSchedule": {"exponent": 1, "rate": "NaN"}}) is None
    assert weather_taker_rate_at(WEATHER_FEE_CHANGE_AT - timedelta(seconds=1)) == Decimal("0.05")
    assert weather_taker_rate_at(WEATHER_FEE_CHANGE_AT) == Decimal("0.01")


def test_pending_hedge_cannot_reduce_station_day_risk() -> None:
    cold = QuestionTemperatureRange(None, Decimal(15), "C", "maximum")
    long_yes = TemperatureExposure(cold, "Yes", Decimal(10), Decimal(6))
    hedge_open = TemperatureExposure(cold, "No", Decimal(10), Decimal(5), pending=True)
    hedge_filled = TemperatureExposure(cold, "No", Decimal(10), Decimal(5))
    assert worst_temperature_loss([long_yes, hedge_open]) == Decimal(6)
    assert worst_temperature_loss([long_yes, hedge_filled]) == Decimal(1)


async def test_journal_keeps_one_hourly_sample_per_state_revision_and_archives_closures(tmp_path) -> None:
    journal = PaperDecisionJournal(tmp_path / "audit.sqlite3")
    signal = {"token_id": "token", "generated_at": "2026-11-19T20:01:00+00:00", "allowed": False}
    trade = {"trade_id": "trade", "pnl": "-1"}
    await journal.append([{"payload": signal}], [{"payload": trade}], "a")
    await journal.append([{"payload": signal}], [{"payload": trade}], "a")
    await journal.append([{"payload": {**signal, "allowed": True}}], [], "a")
    await journal.append([{"payload": signal}], [], "b")
    assert sorted(row["runtime_revision"] for row in journal.read_signals()) == ["a", "a", "b"]
    assert list(journal.read_trades()) == [trade]


async def test_invalid_checkpoint_blocks_entries_without_overwriting_it(tmp_path) -> None:
    path = tmp_path / "paper-state.json"
    path.write_text("{broken", encoding="utf-8")
    settings = Settings(
        execution_mode="paper", database_enabled=False, paper_checkpoint_path=str(path),
        paper_forecast_ensemble_enabled=False, paper_station_day_loss_fraction=Decimal("0.10"),
        paper_taker_simulation_latency_ms=250,
    )
    app = create_app()
    runtime = DiscoveryRuntime(settings, app.state.read_model)
    app.state.runtime = runtime
    try:
        await runtime._restore_paper()
        await runtime._save_local_paper_checkpoint({"cash": "300"})
        assert runtime._paper_entry_block_reason() == "paper_restore_unhealthy"
        assert path.read_text(encoding="utf-8") == "{broken"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/v1/execution/readiness")
        payload = response.json()
        assert response.status_code == 200
        assert payload["paper_profile"]["forecast_enabled"] is False
        assert payload["paper_profile"]["taker_simulation_latency_ms"] == 250
        assert len(payload["code_revision"]) == 16
        assert not payload["ready_for_live"]
        assert "paper_local_checkpoint_unhealthy" in payload["shadow_live_blockers"]
    finally:
        await runtime._close_clients()


def test_a_market_traded_before_operator_midnight_stays_traded_after_it() -> None:
    """2026-11-23 review: "already traded today" filtered by the operator's
    calendar day (America/Mexico_City), so a Tokyo market stopped out at
    05:30Z could be re-bought at 06:00Z, still the same day in Tokyo."""

    from datetime import UTC, date, datetime, timedelta
    from decimal import Decimal

    from weather_trader.config import Settings
    from weather_trader.paper.engine import PaperTradingEngine
    from weather_trader.paper.models import PaperOrder

    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    bought = datetime(2026, 11, 23, 5, 0, tzinfo=UTC)  # 23:00 on the 22nd in CDMX
    engine.orders["tokyo"] = PaperOrder(
        order_id="tokyo",
        signal_id="s",
        market_id="tokyo-market",
        token_id="t",
        title="Tokyo",
        city="Tokyo",
        target_date=date(2026, 11, 23),
        outcome="No",
        side="BUY",
        purpose="ENTRY",
        limit_price=Decimal("0.95"),
        original_shares=Decimal(5),
        remaining_shares=Decimal(0),
        queue_ahead_shares=Decimal(0),
        submitted_at=bought,
        expires_at=bought + timedelta(minutes=5),
        status="FILLED",
    )

    after_midnight_in_mexico = datetime(2026, 11, 23, 6, 30, tzinfo=UTC)
    assert "tokyo-market" in engine._entered_markets_today(after_midnight_in_mexico)
