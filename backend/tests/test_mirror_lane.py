"""Mirror lane: replicate a leader wallet's fills in paper, scaled and lagged."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from weather_trader.market_data import LocalOrderBook
from weather_trader.paper.mirror import MirrorLane, MirrorLedger

LEADER = "0xbf13934a1fec7d3211fc15c138d84ac2a691b91a"
ASSET = "111"


def _book(bid: str | None, ask: str | None, size: str = "500", now: datetime | None = None) -> LocalOrderBook:
    book = LocalOrderBook(ASSET)
    book.apply(
        {
            "event_type": "book",
            "asset_id": ASSET,
            "bids": [{"price": bid, "size": size}] if bid else [],
            "asks": [{"price": ask, "size": size}] if ask else [],
            "hash": f"{bid}-{ask}",
            "timestamp": int((now or datetime.now(UTC)).timestamp() * 1000),
        }
    )
    return book


def _lane(book: LocalOrderBook, rows: list[dict]) -> MirrorLane:
    async def books(ids):
        return {ASSET: book}

    lane = MirrorLane(
        wallets=[LEADER], budget=Decimal(300), scale=Decimal("0.25"), min_notional=Decimal(2),
        max_notional=Decimal(25), max_slippage=Decimal("0.02"), max_trade_age_seconds=180, books=books,
    )

    async def activity(wallet):
        return rows

    lane._activity = activity  # type: ignore[method-assign]
    return lane


def _row(side: str, price: str, size: str, ts: datetime, tx: str) -> dict:
    return {
        "type": "TRADE", "proxyWallet": LEADER, "timestamp": int(ts.timestamp()), "conditionId": "0xc1",
        "size": float(size), "usdcSize": float(Decimal(size) * Decimal(price)), "transactionHash": tx,
        "price": float(price), "asset": ASSET, "side": side, "outcome": "Yes",
        "title": "Will the highest temperature in Manila be 31°C on September 16?", "eventSlug": "manila",
    }


async def test_buy_is_mirrored_scaled_and_capped_at_leader_price_plus_slippage() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    rows = [_row("BUY", "0.30", "200", now - timedelta(seconds=40), "tx1")]  # leader spent $60
    lane = _lane(_book("0.28", "0.31"), rows)

    assert await lane.poll(now) == 1
    pos = lane.ledger.positions[f"{LEADER}|{ASSET}"]
    # 25% of $60 = $15 at the 0.31 ask -> ~48 shares; lag recorded.
    assert abs(pos.shares * Decimal("0.31") - Decimal(15)) < Decimal("0.01")
    assert pos.our_avg_price > Decimal("0.31")  # taker fee inside the cost
    assert pos.leader_avg_price == Decimal("0.30")
    assert 39 <= pos.lag_seconds <= 41
    assert lane.ledger.cash < Decimal(300)
    # Same row again is not mirrored twice.
    assert await lane.poll(now + timedelta(seconds=30)) == 0


async def test_buy_is_skipped_when_the_ask_ran_away_or_the_fill_is_stale() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    lane = _lane(_book("0.28", "0.40"), [_row("BUY", "0.30", "200", now - timedelta(seconds=40), "tx1")])
    assert await lane.poll(now) == 0
    assert lane.ledger.skipped_price == 1

    stale = _lane(_book("0.28", "0.31"), [_row("BUY", "0.30", "200", now - timedelta(hours=3), "tx0")])
    assert await stale.poll(now) == 0
    assert not stale.ledger.positions
    # ...but the leader's holding is still tracked so a later SELL is proportioned right.
    assert stale._leader_net[f"{LEADER}|{ASSET}"] == Decimal(200)


async def test_sell_mirrors_the_leaders_fraction_and_books_both_pnls() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    book = _book("0.28", "0.31")
    lane = _lane(book, [_row("BUY", "0.30", "200", now - timedelta(seconds=40), "tx1")])
    await lane.poll(now)
    pos = lane.ledger.positions[f"{LEADER}|{ASSET}"]
    our_shares = pos.shares

    later = now + timedelta(hours=18)
    book.apply({"event_type": "book", "asset_id": ASSET, "bids": [{"price": "0.90", "size": "500"}],
                "asks": [{"price": "0.93", "size": "500"}], "hash": "h2", "timestamp": int(later.timestamp() * 1000)})
    lane._activity = _lane(book, [
        _row("BUY", "0.30", "200", now - timedelta(seconds=40), "tx1"),
        _row("SELL", "0.92", "200", later - timedelta(seconds=20), "tx2"),
    ])._activity
    assert await lane.poll(later) == 1
    assert f"{LEADER}|{ASSET}" not in lane.ledger.positions  # sold everything (leader sold 100%)
    trade = lane.ledger.trades[-1]
    assert trade.side == "SELL" and trade.shares == our_shares and trade.price == Decimal("0.90")
    assert lane.ledger.realized_pnl > Decimal(20)  # ~48 shares * (0.90 - 0.31) minus fees
    # The leader made (0.92 - 0.30) on the shares we mirrored -> capture ratio < 1 but positive.
    assert lane.ledger.leader_realized_pnl > lane.ledger.realized_pnl > 0
    assert 0 < lane.metrics()["mirror_capture_ratio"] < 1


async def test_partial_leader_sell_sells_the_same_fraction() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    book = _book("0.28", "0.31")
    lane = _lane(book, [_row("BUY", "0.30", "200", now - timedelta(seconds=40), "tx1")])
    await lane.poll(now)
    before = lane.ledger.positions[f"{LEADER}|{ASSET}"].shares
    later = now + timedelta(hours=2)
    book.apply({"event_type": "book", "asset_id": ASSET, "bids": [{"price": "0.60", "size": "500"}],
                "asks": [{"price": "0.63", "size": "500"}], "hash": "h3", "timestamp": int(later.timestamp() * 1000)})
    lane._activity = _lane(book, [
        _row("BUY", "0.30", "200", now - timedelta(seconds=40), "tx1"),
        _row("SELL", "0.62", "100", later - timedelta(seconds=20), "tx2"),  # half
    ])._activity
    await lane.poll(later)
    after = lane.ledger.positions[f"{LEADER}|{ASSET}"].shares
    assert abs(after - before / 2) < Decimal("0.01")


def test_ledger_round_trips_through_its_checkpoint() -> None:
    now = datetime(2026, 9, 15, 12, tzinfo=UTC)
    ledger = MirrorLedger(budget=Decimal(300), cash=Decimal("250.5"))
    ledger.started_at = now
    ledger.seen = {"a", "b"}
    from weather_trader.paper.mirror import MirrorPosition, MirrorTrade
    ledger.positions["k"] = MirrorPosition(
        key="k", leader=LEADER, asset=ASSET, condition_id="0xc1", title="t", outcome="Yes",
        shares=Decimal("48.3"), cost=Decimal("15.2"), leader_shares=Decimal(200), leader_cost=Decimal(60),
        leader_avg_price=Decimal("0.30"), our_avg_price=Decimal("0.3147"), opened_at=now, lag_seconds=40.0,
    )
    ledger.trades.append(MirrorTrade(
        leader=LEADER, asset=ASSET, title="t", outcome="Yes", side="BUY", shares=Decimal("48.3"),
        price=Decimal("0.31"), leader_price=Decimal("0.30"), lag_seconds=40.0, pnl=None, at=now, reason="mirror_buy",
    ))
    restored = MirrorLedger.restore(ledger.snapshot(), Decimal(300))
    assert restored.cash == Decimal("250.5")
    assert restored.positions["k"].shares == Decimal("48.3")
    assert restored.trades[0].pnl is None and restored.trades[0].price == Decimal("0.31")
    assert restored.seen == {"a", "b"}
