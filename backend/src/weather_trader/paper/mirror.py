"""Mirror lane: replicate a leader wallet's temperature-market trades in paper.

2026-09-15 census of every temperature-market trade over three days (3,366
markets, 5,603 wallets) found that the wallets making real money split into
two camps: speed racers with 6-second holds (uncopyable -- see AGENTS.md (n))
and forecast-style traders who buy cheap bins a day ahead, hold ~18-27h, and
sell as the market converges. The best of the latter (``Bilberry``,
0xbf13934a...) made $760-3,982 on each of nine consecutive days, 80% of its
962 sold positions winning +65% against -24% losses, with its open book flat.
An 18-hour hold is copyable with a one-minute lag, so this lane follows such
wallets: every BUY they print is mirrored at up to their price plus a small
slippage allowance, scaled to our budget; every SELL is mirrored in proportion.

Deliberately isolated from the forecast/sealed lanes: its own ledger, its own
budget, its own checkpoint. Its job in shadow mode is one number -- the share
of the leader's per-position return we actually capture after the lag -- so
the go/no-go for real money is measured, not argued.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from typing import Any

import httpx

from weather_trader.market_data import LocalOrderBook

logger = logging.getLogger(__name__)

DATA_API = "https://data-api.polymarket.com"


@dataclass
class MirrorPosition:
    key: str  # leader wallet + asset
    leader: str
    asset: str
    condition_id: str
    title: str
    outcome: str
    shares: Decimal
    cost: Decimal
    leader_shares: Decimal  # leader's net holding as we track it
    leader_cost: Decimal
    leader_avg_price: Decimal
    our_avg_price: Decimal
    opened_at: datetime
    lag_seconds: float
    event_slug: str = ""

    def city_line(self) -> str:
        return f"🌎 <b>{escape(self.title)}</b> · {escape(self.outcome)}"


@dataclass
class MirrorTrade:
    leader: str
    asset: str
    title: str
    outcome: str
    side: str
    shares: Decimal
    price: Decimal
    leader_price: Decimal
    lag_seconds: float
    pnl: Decimal | None
    at: datetime
    reason: str


@dataclass
class MirrorLedger:
    budget: Decimal
    cash: Decimal
    positions: dict[str, MirrorPosition] = field(default_factory=dict)
    trades: list[MirrorTrade] = field(default_factory=list)
    realized_pnl: Decimal = Decimal(0)
    leader_realized_pnl: Decimal = Decimal(0)  # leader's P&L on the SAME positions we mirrored
    skipped_price: int = 0
    skipped_budget: int = 0
    skipped_depth: int = 0
    seen: set[str] = field(default_factory=set)
    started_at: datetime | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "budget": str(self.budget),
            "cash": str(self.cash),
            "realized_pnl": str(self.realized_pnl),
            "leader_realized_pnl": str(self.leader_realized_pnl),
            "skipped_price": self.skipped_price,
            "skipped_budget": self.skipped_budget,
            "skipped_depth": self.skipped_depth,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "positions": [
                {**{k: (str(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, datetime) else v) for k, v in p.__dict__.items()}}
                for p in self.positions.values()
            ],
            "trades": [
                {**{k: (str(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, datetime) else v) for k, v in t.__dict__.items()}}
                for t in self.trades[-500:]
            ],
            "seen": sorted(self.seen)[-2000:],
        }

    @classmethod
    def restore(cls, payload: dict[str, Any], budget: Decimal) -> MirrorLedger:
        ledger = cls(budget=budget, cash=Decimal(str(payload.get("cash", budget))))
        ledger.realized_pnl = Decimal(str(payload.get("realized_pnl", "0")))
        ledger.leader_realized_pnl = Decimal(str(payload.get("leader_realized_pnl", "0")))
        ledger.skipped_price = int(payload.get("skipped_price", 0))
        ledger.skipped_budget = int(payload.get("skipped_budget", 0))
        ledger.skipped_depth = int(payload.get("skipped_depth", 0))
        ledger.seen = set(payload.get("seen", []))
        started = payload.get("started_at")
        ledger.started_at = datetime.fromisoformat(started) if started else None
        for p in payload.get("positions", []):
            pos = MirrorPosition(
                key=p["key"], leader=p["leader"], asset=p["asset"], condition_id=p["condition_id"],
                title=p["title"], outcome=p["outcome"], shares=Decimal(p["shares"]), cost=Decimal(p["cost"]),
                leader_shares=Decimal(p["leader_shares"]), leader_cost=Decimal(p["leader_cost"]),
                leader_avg_price=Decimal(p["leader_avg_price"]), our_avg_price=Decimal(p["our_avg_price"]),
                opened_at=datetime.fromisoformat(p["opened_at"]), lag_seconds=float(p["lag_seconds"]),
                event_slug=p.get("event_slug", ""),
            )
            ledger.positions[pos.key] = pos
        for t in payload.get("trades", []):
            ledger.trades.append(MirrorTrade(
                leader=t["leader"], asset=t["asset"], title=t["title"], outcome=t["outcome"], side=t["side"],
                shares=Decimal(t["shares"]), price=Decimal(t["price"]), leader_price=Decimal(t["leader_price"]),
                lag_seconds=float(t["lag_seconds"]), pnl=Decimal(t["pnl"]) if t.get("pnl") is not None else None,
                at=datetime.fromisoformat(t["at"]), reason=t["reason"],
            ))
        return ledger


class MirrorLane:
    def __init__(
        self,
        *,
        wallets: Iterable[str],
        budget: Decimal,
        scale: Decimal,
        min_notional: Decimal,
        max_notional: Decimal,
        max_slippage: Decimal,
        max_trade_age_seconds: int,
        books: Callable[[Iterable[str]], Awaitable[dict[str, LocalOrderBook]]],
        notify: Callable[[str], None] | None = None,
        client: httpx.AsyncClient | None = None,
        taker_fee: Callable[[Decimal, Decimal], Decimal] | None = None,
    ) -> None:
        self.wallets = [w.strip().lower() for w in wallets if w.strip()]
        self.scale = scale
        self.min_notional = min_notional
        self.max_notional = max_notional
        self.max_slippage = max_slippage
        self.max_trade_age_seconds = max_trade_age_seconds
        self._books = books
        self._notify = notify or (lambda _: None)
        self._client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        self._owns_client = client is None
        self._taker_fee = taker_fee or (lambda shares, price: Decimal("0.05") * price * (1 - price) * shares)
        self.ledger = MirrorLedger(budget=budget, cash=budget)
        self.last_poll_at: datetime | None = None
        self.last_error: str | None = None
        # leader net holdings we have observed since start: (leader, asset) -> shares
        self._leader_net: dict[str, Decimal] = {}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ---------------------------------------------------------------- polling
    async def _activity(self, wallet: str) -> list[dict[str, Any]]:
        response = await self._client.get(
            f"{DATA_API}/activity", params={"user": wallet, "limit": 200, "offset": 0}
        )
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, list) else []

    async def poll(self, now: datetime | None = None) -> int:
        """One pass over every leader: mirror new fills. Returns mirrored count."""

        now = now or datetime.now(UTC)
        if self.ledger.started_at is None:
            self.ledger.started_at = now
        mirrored = 0
        for wallet in self.wallets:
            try:
                rows = await self._activity(wallet)
            except Exception as exc:  # noqa: BLE001 - keep the lane alive
                self.last_error = type(exc).__name__
                logger.warning("Mirror lane: activity fetch failed for %s: %s", wallet[:10], type(exc).__name__)
                continue
            trades = [r for r in rows if r.get("type") == "TRADE" and "temperature" in (r.get("title") or "").lower()]
            trades.sort(key=lambda r: r.get("timestamp", 0))
            for row in trades:
                key = f"{row.get('transactionHash')}|{row.get('asset')}|{row.get('side')}|{row.get('size')}"
                if key in self.ledger.seen:
                    continue
                self.ledger.seen.add(key)
                age = now.timestamp() - float(row.get("timestamp", 0))
                if age > self.max_trade_age_seconds:
                    # Older than our window: history from before we started
                    # (or a poll gap). Track the leader's holding but never
                    # chase a stale price.
                    self._track_leader(wallet, row)
                    continue
                try:
                    if await self._mirror(wallet, row, now, lag=age):
                        mirrored += 1
                except Exception as exc:
                    self.last_error = type(exc).__name__
                    logger.exception("Mirror lane: failed to mirror a fill")
        self.last_poll_at = now
        if len(self.ledger.seen) > 6000:
            self.ledger.seen = set(sorted(self.ledger.seen)[-4000:])
        return mirrored

    def _track_leader(self, wallet: str, row: dict[str, Any]) -> None:
        k = f"{wallet}|{row.get('asset')}"
        size = Decimal(str(row.get("size", 0)))
        self._leader_net[k] = self._leader_net.get(k, Decimal(0)) + (size if row.get("side") == "BUY" else -size)

    # ---------------------------------------------------------------- mirroring
    async def _mirror(self, wallet: str, row: dict[str, Any], now: datetime, *, lag: float) -> bool:
        asset = str(row.get("asset"))
        side = str(row.get("side"))
        leader_price = Decimal(str(row.get("price")))
        leader_size = Decimal(str(row.get("size")))
        leader_usd = Decimal(str(row.get("usdcSize", leader_price * leader_size)))
        key = f"{wallet}|{asset}"
        before = self._leader_net.get(key, Decimal(0))
        self._track_leader(wallet, row)
        books = await self._books([asset])
        book = books.get(asset)
        if side == "BUY":
            return self._mirror_buy(wallet, row, key, asset, leader_price, leader_size, leader_usd, book, now, lag)
        return self._mirror_sell(key, asset, leader_price, leader_size, before, book, now, lag, row)

    def _mirror_buy(
        self, wallet: str, row: dict[str, Any], key: str, asset: str, leader_price: Decimal,
        leader_size: Decimal, leader_usd: Decimal, book: LocalOrderBook | None, now: datetime,
        lag: float,
    ) -> bool:
        target_usd = min(self.max_notional, max(self.min_notional, leader_usd * self.scale))
        if book is None or book.best_ask is None:
            self.ledger.skipped_depth += 1
            return False
        ceiling = leader_price + self.max_slippage
        ask = book.best_ask
        if ask > ceiling:
            self.ledger.skipped_price += 1
            return False
        depth = book.ask_depth_at_or_below(ceiling)
        shares = min(target_usd / ask, depth)
        if shares * ask < self.min_notional:
            self.ledger.skipped_depth += 1
            return False
        cost = shares * ask + self._taker_fee(shares, ask)
        if cost > self.ledger.cash:
            self.ledger.skipped_budget += 1
            return False
        self.ledger.cash -= cost
        pos = self.ledger.positions.get(key)
        if pos is None:
            pos = MirrorPosition(
                key=key, leader=wallet, asset=asset, condition_id=str(row.get("conditionId")),
                title=str(row.get("title")), outcome=str(row.get("outcome")), shares=Decimal(0), cost=Decimal(0),
                leader_shares=Decimal(0), leader_cost=Decimal(0), leader_avg_price=leader_price,
                our_avg_price=ask, opened_at=now, lag_seconds=lag, event_slug=str(row.get("eventSlug") or ""),
            )
            self.ledger.positions[key] = pos
        pos.shares += shares
        pos.cost += cost
        pos.our_avg_price = pos.cost / pos.shares
        pos.leader_shares += leader_size
        pos.leader_cost += leader_usd
        pos.leader_avg_price = pos.leader_cost / pos.leader_shares if pos.leader_shares else leader_price
        self.ledger.trades.append(MirrorTrade(
            leader=wallet, asset=asset, title=pos.title, outcome=pos.outcome, side="BUY", shares=shares,
            price=ask, leader_price=leader_price, lag_seconds=lag, pnl=None, at=now, reason="mirror_buy",
        ))
        self._notify(
            "🪞 <b>ESPEJO · compra</b>\n"
            f"{pos.city_line()}\n"
            f"líder pagó {leader_price:.3f} · nosotros {ask:.3f} · retraso {lag:.0f}s\n"
            f"{shares:.2f} acciones · ${shares * ask:.2f}"
        )
        return True

    def _mirror_sell(
        self, key: str, asset: str, leader_price: Decimal, leader_size: Decimal,
        leader_before: Decimal, book: LocalOrderBook | None, now: datetime, lag: float,
        row: dict[str, Any],
    ) -> bool:
        pos = self.ledger.positions.get(key)
        if pos is None or pos.shares <= 0:
            return False
        # Sell the same fraction of our holding the leader sold of theirs.
        fraction = min(Decimal(1), leader_size / leader_before) if leader_before > 0 else Decimal(1)
        shares = pos.shares if fraction >= Decimal("0.95") else pos.shares * fraction
        if book is None or book.best_bid is None:
            self.ledger.skipped_depth += 1
            return False
        bid = book.best_bid
        depth = book.bid_depth_at_or_above(max(Decimal("0.001"), leader_price - self.max_slippage))
        shares = min(shares, depth) if depth > 0 else Decimal(0)
        if shares <= 0:
            self.ledger.skipped_depth += 1
            return False
        proceeds = shares * bid - self._taker_fee(shares, bid)
        allocated = pos.cost * shares / pos.shares
        pnl = proceeds - allocated
        leader_pnl = (leader_price - pos.leader_avg_price) * (pos.leader_shares * shares / pos.shares)
        self.ledger.cash += proceeds
        self.ledger.realized_pnl += pnl
        self.ledger.leader_realized_pnl += leader_pnl
        pos.shares -= shares
        pos.cost -= allocated
        pos.leader_shares = max(Decimal(0), pos.leader_shares - leader_size)
        if pos.shares <= Decimal("0.0001"):
            del self.ledger.positions[key]
        self.ledger.trades.append(MirrorTrade(
            leader=pos.leader, asset=asset, title=pos.title, outcome=pos.outcome, side="SELL", shares=shares,
            price=bid, leader_price=leader_price, lag_seconds=lag, pnl=pnl, at=now, reason="mirror_sell",
        ))
        self._notify(
            ("🪞✅ <b>ESPEJO · venta</b>" if pnl >= 0 else "🪞🔴 <b>ESPEJO · venta</b>") + "\n"
            f"{pos.city_line()}\n"
            f"líder vendió a {leader_price:.3f} · nosotros {bid:.3f} · retraso {lag:.0f}s\n"
            f"P&amp;L <b>{pnl:+.2f}</b> (líder en la misma posición: {leader_pnl:+.2f})"
        )
        return True

    # ---------------------------------------------------------------- resolution
    async def settle_resolved(self, now: datetime | None = None) -> int:
        """Settle positions whose market has resolved (gamma outcomePrices)."""

        now = now or datetime.now(UTC)
        settled = 0
        for key, pos in list(self.ledger.positions.items()):
            if (now - pos.opened_at).total_seconds() < 6 * 3600:
                continue
            try:
                r = await self._client.get(
                    "https://gamma-api.polymarket.com/markets", params={"condition_ids": pos.condition_id}
                )
                g = r.json()
                market = g[0] if isinstance(g, list) and g else None
                if not market:
                    continue
                prices = [Decimal(str(x)) for x in json.loads(market["outcomePrices"])]
                tokens = json.loads(market["clobTokenIds"])
                idx = tokens.index(pos.asset)
                px = prices[idx]
            except (httpx.HTTPError, ArithmeticError, IndexError, KeyError, TypeError, ValueError) as exc:
                logger.debug("Unusable resolution data: %s", type(exc).__name__)
                continue
            if px >= Decimal("0.99") or px <= Decimal("0.01"):
                value = pos.shares * (Decimal(1) if px >= Decimal("0.99") else Decimal(0))
                pnl = value - pos.cost
                leader_pnl = pos.leader_shares * ((Decimal(1) if px >= Decimal("0.99") else Decimal(0)) - pos.leader_avg_price)
                self.ledger.cash += value
                self.ledger.realized_pnl += pnl
                self.ledger.leader_realized_pnl += leader_pnl
                del self.ledger.positions[key]
                settled += 1
                self.ledger.trades.append(MirrorTrade(
                    leader=pos.leader, asset=pos.asset, title=pos.title, outcome=pos.outcome, side="SETTLE",
                    shares=pos.shares, price=Decimal(1) if px >= Decimal("0.99") else Decimal(0),
                    leader_price=pos.leader_avg_price, lag_seconds=0, pnl=pnl, at=now,
                    reason="resolved_win" if px >= Decimal("0.99") else "resolved_loss",
                ))
                self._notify(
                    ("🪞✅ <b>ESPEJO · resuelta ganada</b>" if pnl >= 0 else "🪞🔴 <b>ESPEJO · resuelta perdida</b>")
                    + f"\n{pos.city_line()}\nP&amp;L <b>{pnl:+.2f}</b>"
                )
        return settled

    # ---------------------------------------------------------------- reporting
    def metrics(self) -> dict[str, Any]:
        trades = [t for t in self.ledger.trades if t.pnl is not None]
        wins = sum(1 for t in trades if t.pnl and t.pnl > 0)
        losses = sum(1 for t in trades if t.pnl and t.pnl < 0)
        capture = (
            float(self.ledger.realized_pnl / self.ledger.leader_realized_pnl)
            if self.ledger.leader_realized_pnl not in (0, Decimal(0))
            else None
        )
        return {
            "mirror_wallets": ",".join(w[:10] for w in self.wallets),
            "mirror_cash": float(self.ledger.cash),
            "mirror_budget": float(self.ledger.budget),
            "mirror_open_positions": len(self.ledger.positions),
            "mirror_open_cost": float(sum(p.cost for p in self.ledger.positions.values())),
            "mirror_realized_pnl": float(self.ledger.realized_pnl),
            "mirror_leader_pnl_same_positions": float(self.ledger.leader_realized_pnl),
            "mirror_capture_ratio": capture,
            "mirror_closed": len(trades),
            "mirror_wins": wins,
            "mirror_losses": losses,
            "mirror_skipped_price": self.ledger.skipped_price,
            "mirror_skipped_budget": self.ledger.skipped_budget,
            "mirror_skipped_depth": self.ledger.skipped_depth,
            "mirror_last_poll_at": self.last_poll_at.isoformat() if self.last_poll_at else None,
            "mirror_last_error": self.last_error,
            "mirror_started_at": self.ledger.started_at.isoformat() if self.ledger.started_at else None,
        }

