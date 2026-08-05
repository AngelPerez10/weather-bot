from pathlib import Path

import pytest

from snipe_bot.store import PaperStore, _day_key


def test_day_key_uses_mexico_local_date_not_utc():
    # Saturday 2026-08-01 20:00 in Mexico City == Sunday 2026-08-02 02:00 UTC
    saturday_evening_mexico = 1_785_636_000
    assert _day_key(saturday_evening_mexico) == "2026-08-01"


def test_daily_pnl_buckets_to_mexico_local_day(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Over",
        title="Match O/U",
        category="sports",
        price=0.99,
        notional_usd=2.5,
        ts=1_785_636_000 - 60,
    )
    store.record_redeem(market_id="m1", outcome="Over", payout=1.0, ts=1_785_636_000)
    assert "2026-08-01" in store.daily_realized
    assert "2026-08-02" not in store.daily_realized


def test_pnl_history_rebuckets_stale_utc_daily_map(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Over",
        title="Match O/U 0.5",
        category="sports",
        price=0.99,
        notional_usd=2.5,
        ts=1_785_636_000 - 60,
    )
    store.record_redeem(market_id="m1", outcome="Over", payout=1.0, ts=1_785_636_000)
    # Simulate a legacy UTC persistence bug.
    store.daily_realized = {"2026-08-02": store.realized_pnl}
    store.daily_at = {"2026-08-02": 1_785_636_000}
    history = store.pnl_history()
    assert "2026-08-01" in history["daily"]
    assert "2026-08-02" not in history["daily"]


def test_buy_then_redeem_win(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Over",
        title="Thunder vs 76ers O/U 214.5",
        category="sports",
        price=0.99,
        notional_usd=25.0,
        ts=1_700_000_000,
    )
    assert store.deployed_usd() == 25.0
    trip = store.record_redeem(market_id="m1", outcome="Over", payout=1.0, ts=1_700_000_100)
    assert trip["result"] == "win"
    assert trip["pnl"] == pytest.approx(25.0 / 0.99 - 25.0, rel=1e-3)
    assert store.deployed_usd() == 0.0
    assert store.trade_record() == {"wins": 1, "losses": 0, "sells": 1}


def test_buy_then_redeem_loss(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Over",
        title="Thunder vs 76ers O/U 214.5",
        category="sports",
        price=0.99,
        notional_usd=25.0,
        ts=1_700_000_000,
    )
    trip = store.record_redeem(market_id="m1", outcome="Over", payout=0.0, ts=1_700_000_100)
    assert trip["result"] == "loss"
    assert trip["pnl"] == pytest.approx(-25.0, rel=1e-3)
    assert store.deployed_usd() == 0.0
    assert store.trade_record() == {"wins": 0, "losses": 1, "sells": 1}


def test_buy_then_redeem_flat_is_not_win_or_loss(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Under",
        title="Thunder vs 76ers O/U 214.5",
        category="sports",
        price=1.0,
        notional_usd=25.0,
        ts=1_700_000_000,
    )
    trip = store.record_redeem(market_id="m1", outcome="Under", payout=1.0, ts=1_700_000_100)
    assert trip["result"] == "flat"
    assert trip["pnl"] == pytest.approx(0.0)
    assert store.trade_record() == {"wins": 0, "losses": 0, "sells": 1}
