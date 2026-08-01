from pathlib import Path

import pytest

from snipe_bot.store import PaperStore


def test_buy_then_redeem_win(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Up",
        title="Bitcoin Up or Down",
        category="crypto_updown",
        price=0.99,
        notional_usd=25.0,
        ts=1_700_000_000,
    )
    assert store.deployed_usd() == 25.0
    trip = store.record_redeem(market_id="m1", outcome="Up", payout=1.0, ts=1_700_000_100)
    assert trip["result"] == "win"
    assert trip["pnl"] == pytest.approx(25.0 / 0.99 - 25.0, rel=1e-3)
    assert store.deployed_usd() == 0.0
    assert store.trade_record() == {"wins": 1, "losses": 0, "sells": 1}


def test_buy_then_redeem_loss(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Up",
        title="Bitcoin Up or Down",
        category="crypto_updown",
        price=0.99,
        notional_usd=25.0,
        ts=1_700_000_000,
    )
    trip = store.record_redeem(market_id="m1", outcome="Up", payout=0.0, ts=1_700_000_100)
    assert trip["result"] == "loss"
    assert trip["pnl"] == pytest.approx(-25.0, rel=1e-3)
    assert store.deployed_usd() == 0.0
    assert store.trade_record() == {"wins": 0, "losses": 1, "sells": 1}
