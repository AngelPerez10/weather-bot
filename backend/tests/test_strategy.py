from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from snipe_bot.config import Settings
from snipe_bot.store import PaperStore
from snipe_bot.strategy import run_entries, run_redeems, run_cycle, size_order


def _candidate(
    *,
    market_id: str = "m1",
    token_id: str = "t1",
    outcome: str = "Up",
    title: str = "Bitcoin Up or Down",
    category: str = "crypto_updown",
    ask: float = 0.99,
    ask_size: float = 1000.0,
) -> dict[str, Any]:
    return {
        "market_id": market_id,
        "token_id": token_id,
        "outcome": outcome,
        "title": title,
        "category": category,
        "ask": ask,
        "ask_size": ask_size,
    }


def test_size_full_order():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    assert size_order(0.99, ask_size=1000, settings=s) == 25.0


def test_size_skip_below_min_ask():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    assert size_order(0.97, ask_size=1000, settings=s) is None


def test_size_depth_cap():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    assert size_order(0.99, ask_size=10, settings=s) == pytest.approx(9.9)


def test_size_insufficient_depth():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    assert size_order(0.99, ask_size=4, settings=s) is None


def test_run_entries_buys_qualified_candidate(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    result = run_entries(store, Settings(), [_candidate()])

    assert result.trades == 1
    assert result.signals == 1
    assert result.considered == 1
    assert store.open_positions()
    assert store.deployed_usd() == pytest.approx(25.0)
    signals = store.recent_signals(limit=10)
    assert len(signals) == 1
    assert signals[0].qualified is True
    assert signals[0].ask == pytest.approx(0.99)


def test_run_entries_skips_deploy_cap(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(max_deploy_usd=25.0, order_usd=25.0)
    store.record_buy(
        market_id="existing",
        token_id="t0",
        outcome="Yes",
        title="Existing",
        category="sports_late",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )

    result = run_entries(store, settings, [_candidate(market_id="m2", token_id="t2")])

    assert result.trades == 0
    assert result.signals == 1
    assert result.skipped_reasons["deploy_cap"] == 1


def test_run_entries_skips_duplicate_position(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Up",
        title="Bitcoin Up or Down",
        category="crypto_updown",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )

    result = run_entries(store, Settings(), [_candidate()])

    assert result.trades == 0
    assert result.signals == 1
    assert result.skipped_reasons["duplicate_position"] == 1


def test_run_entries_skips_insufficient_cash(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=10.0)

    result = run_entries(store, Settings(order_usd=25.0), [_candidate()])

    assert result.trades == 0
    assert result.signals == 1
    assert result.skipped_reasons["insufficient_cash"] == 1


def test_run_entries_skips_below_min_ask(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)

    result = run_entries(store, Settings(), [_candidate(ask=0.97)])

    assert result.trades == 0
    assert result.signals == 0
    assert result.skipped_reasons["below_min_ask"] == 1


def test_run_entries_skips_insufficient_depth(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)

    result = run_entries(store, Settings(), [_candidate(ask_size=4)])

    assert result.trades == 0
    assert result.signals == 0
    assert result.skipped_reasons["insufficient_depth"] == 1


@pytest.mark.asyncio
async def test_run_redeems_closed_positions(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Up",
        title="Bitcoin Up or Down",
        category="crypto_updown",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )
    client = AsyncMock()
    with patch(
        "snipe_bot.strategy.fetch_resolution",
        new=AsyncMock(
            return_value={"closed": True, "payouts": {"Up": 1.0, "Down": 0.0}},
        ),
    ):
        exits = await run_redeems(store, Settings(), client, ts=100)

    assert exits == 1
    assert store.open_positions() == []
    assert store.trade_record()["wins"] == 1


@pytest.mark.asyncio
async def test_run_cycle_integrates_entries_and_redeems(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.status = "running"
    client = AsyncMock()

    from snipe_bot.polymarket import MarketCandidate

    candidate = MarketCandidate(
        condition_id="m-new",
        token_id="t-new",
        outcome="Yes",
        title="Late sports market",
        slug="late-sports",
        event_slug="late-sports",
        category="sports_late",
    )

    with (
        patch(
            "snipe_bot.strategy.fetch_active_markets",
            new=AsyncMock(return_value=[candidate]),
        ),
        patch(
            "snipe_bot.strategy.fetch_best_ask",
            new=AsyncMock(return_value=(0.99, 1000.0)),
        ),
        patch(
            "snipe_bot.strategy.fetch_resolution",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await run_cycle(store, Settings(), client)

    assert result.considered == 1
    assert result.trades == 1
    assert result.exits == 0
    assert len(store.open_positions()) == 1
