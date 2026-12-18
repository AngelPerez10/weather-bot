"""Distribution lane: buy the probable temperature bins cheaply a day ahead,
sell as the market converges, cut the bins that die -- with OUR forecast.

Why this replaces everything else (2026-09-15, user's decision): the three-day
census of every temperature-market trade (AGENTS.md (n)/(s)) showed the only
copyable money in these markets is made by traders who buy 2-3 cheap bins per
event ~18h ahead (median entry ~0.54), sell at ~0.73 once the day converges,
and dump losers at ~-24% instead of riding them to zero -- 80% hit rate and
+65% per win. The wallet doing exactly what our old lanes did (0.985 entries,
hold hours) was 1,411-43 and net negative. Arithmetic, not luck.

The lane is self-contained: its own ledger, budget, checkpoint and loop.
Inputs are the bot's own ensemble forecast (182 members, 4 models) for today
and tomorrow, the live station extremes for today, and REST order books.

Probability of a bin = share of ensemble members whose extreme, rounded to
the market's unit the way settlement rounds, lands in the bin. For today's
markets the running extreme sharpens it: a bin the extreme already passed is
0, a bin the extreme has locked is 1.

Entry (per event = station + local day + max/min): the top bins by
probability (`max_bins_per_event`), each with p >= `min_probability`, bought
at the ask only if ask <= `max_entry_price` and the expected return
p/ask - 1 >= `min_expected_return`. Sized from `event_budget` in proportion
to probability, capped per position and by ask depth.

Exit each cycle: take profit when the bid reaches `take_profit_bid`; sell an
overpriced bin (bid well above our probability); cut a dying bin (p <=
`cut_probability`) while a bid still exists; otherwise hold to settlement.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from weather_trader.discovery.gamma import parse_market_resolution
from weather_trader.market_data import LocalOrderBook
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    celsius_to_unit,
)
from weather_trader.weather import EnsembleExtremeForecast

from .engine import StationExtrema

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BinMarket:
    """One Yes-token bin of a temperature event, as the lane sees it."""

    market_id: str
    condition_id: str
    token_id: str
    title: str
    city: str
    station_id: str
    timezone: str
    local_date: date
    represented: QuestionTemperatureRange

    @property
    def event_key(self) -> tuple[str, date, str]:
        return (self.station_id, self.local_date, self.represented.kind)


@dataclass
class DistPosition:
    token_id: str
    market_id: str
    condition_id: str
    title: str
    city: str
    station_id: str
    local_date: date
    kind: str
    shares: Decimal
    cost: Decimal
    avg_price: Decimal
    probability_at_entry: Decimal
    opened_at: datetime
    last_probability: Decimal


@dataclass
class DistTrade:
    token_id: str
    title: str
    city: str
    side: str
    shares: Decimal
    price: Decimal
    pnl: Decimal | None
    probability: Decimal
    at: datetime
    reason: str
    hold_hours: float = 0.0


@dataclass
class DistLedger:
    budget: Decimal
    cash: Decimal
    positions: dict[str, DistPosition] = field(default_factory=dict)
    trades: list[DistTrade] = field(default_factory=list)
    realized_pnl: Decimal = Decimal(0)
    skipped_price: int = 0
    skipped_return: int = 0
    skipped_depth: int = 0
    skipped_budget: int = 0
    skipped_too_good: int = 0
    entered_events: dict[str, str] = field(default_factory=dict)  # event key -> first entry iso
    started_at: datetime | None = None

    def snapshot(self) -> dict[str, Any]:
        def enc(v: Any) -> Any:
            if isinstance(v, Decimal):
                return str(v)
            if isinstance(v, (datetime, date)):
                return v.isoformat()
            return v

        return {
            "budget": str(self.budget),
            "cash": str(self.cash),
            "realized_pnl": str(self.realized_pnl),
            "skipped_price": self.skipped_price,
            "skipped_return": self.skipped_return,
            "skipped_depth": self.skipped_depth,
            "skipped_budget": self.skipped_budget,
            "skipped_too_good": self.skipped_too_good,
            "entered_events": dict(self.entered_events),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "positions": [{k: enc(v) for k, v in p.__dict__.items()} for p in self.positions.values()],
            "trades": [{k: enc(v) for k, v in t.__dict__.items()} for t in self.trades[-1000:]],
        }

    @classmethod
    def restore(cls, payload: dict[str, Any], budget: Decimal) -> DistLedger:
        ledger = cls(budget=budget, cash=Decimal(str(payload.get("cash", budget))))
        ledger.realized_pnl = Decimal(str(payload.get("realized_pnl", "0")))
        for k in ("skipped_price", "skipped_return", "skipped_depth", "skipped_budget", "skipped_too_good"):
            setattr(ledger, k, int(payload.get(k, 0)))
        ledger.entered_events = dict(payload.get("entered_events", {}))
        started = payload.get("started_at")
        ledger.started_at = datetime.fromisoformat(started) if started else None
        for p in payload.get("positions", []):
            pos = DistPosition(
                token_id=p["token_id"], market_id=p["market_id"], condition_id=p["condition_id"], title=p["title"],
                city=p["city"], station_id=p["station_id"], local_date=date.fromisoformat(p["local_date"]),
                kind=p["kind"], shares=Decimal(p["shares"]), cost=Decimal(p["cost"]), avg_price=Decimal(p["avg_price"]),
                probability_at_entry=Decimal(p["probability_at_entry"]), opened_at=datetime.fromisoformat(p["opened_at"]),
                last_probability=Decimal(p["last_probability"]),
            )
            ledger.positions[pos.token_id] = pos
        for t in payload.get("trades", []):
            ledger.trades.append(DistTrade(
                token_id=t["token_id"], title=t["title"], city=t["city"], side=t["side"], shares=Decimal(t["shares"]),
                price=Decimal(t["price"]), pnl=Decimal(t["pnl"]) if t.get("pnl") is not None else None,
                probability=Decimal(t["probability"]), at=datetime.fromisoformat(t["at"]), reason=t["reason"],
                hold_hours=float(t.get("hold_hours", 0)),
            ))
        return ledger


def bin_probability(
    forecast: EnsembleExtremeForecast | None,
    represented: QuestionTemperatureRange,
    extrema: StationExtrema | None,
    station_bias: tuple[Decimal, Decimal] | None = None,
) -> Decimal | None:
    """Share of ensemble members landing in the bin, sharpened by today's
    running extreme when the market day is under way."""

    if extrema is not None:
        # The running extreme is monotonic: a maximum only rises, a minimum
        # only falls. Compared after rounding to the market unit, the way
        # settlement rounds (an observed 32.0 makes "32 or higher" true).
        if represented.kind == "maximum":
            observed = celsius_to_unit(extrema.maximum_celsius, represented.unit).to_integral_value(
                rounding=ROUND_HALF_UP
            )
            if represented.upper is not None and observed > represented.upper:
                return Decimal(0)
            if represented.upper is None and represented.lower is not None and observed >= represented.lower:
                return Decimal(1)
        else:
            observed = celsius_to_unit(extrema.minimum_celsius, represented.unit).to_integral_value(
                rounding=ROUND_HALF_UP
            )
            if represented.lower is not None and observed < represented.lower:
                return Decimal(0)
            if represented.lower is None and represented.upper is not None and observed <= represented.upper:
                return Decimal(1)
    if forecast is None:
        return None
    members = (
        forecast.member_maxima_celsius
        if represented.kind == "maximum"
        else forecast.member_minima_celsius
    )
    if not members:
        return None
    shift = Decimal(0)
    if station_bias is not None and extrema is None:
        # Only a future day takes the climatological shift; the running day
        # already carries the live bias from the provider.
        shift = station_bias[0] if represented.kind == "maximum" else station_bias[1]
    hits = 0
    for member in members:
        value = celsius_to_unit(member + shift, represented.unit).to_integral_value(rounding=ROUND_HALF_UP)
        if (represented.lower is None or value >= represented.lower) and (
            represented.upper is None or value <= represented.upper
        ):
            hits += 1
    return Decimal(hits) / Decimal(len(members))


class DistributionLane:
    def __init__(
        self,
        *,
        budget: Decimal,
        event_budget: Decimal,
        max_position_notional: Decimal,
        min_notional: Decimal,
        max_bins_per_event: int,
        min_probability: Decimal,
        max_entry_price: Decimal,
        min_expected_return: Decimal,
        take_profit_bid: Decimal,
        overpriced_margin: Decimal,
        cut_probability: Decimal,
        books: Callable[[Iterable[str]], Awaitable[dict[str, LocalOrderBook]]],
        max_events_per_cycle: int = 3,
        max_open_fraction: Decimal = Decimal("0.75"),
        max_expected_return: Decimal = Decimal("2.5"),
        notify: Callable[[str], None] | None = None,
        client: httpx.AsyncClient | None = None,
        taker_fee: Callable[[Decimal, Decimal], Decimal] | None = None,
    ) -> None:
        self.event_budget = event_budget
        self.max_position_notional = max_position_notional
        self.min_notional = min_notional
        self.max_bins_per_event = max_bins_per_event
        self.min_probability = min_probability
        self.max_entry_price = max_entry_price
        self.min_expected_return = min_expected_return
        self.take_profit_bid = take_profit_bid
        self.overpriced_margin = overpriced_margin
        self.cut_probability = cut_probability
        self.max_events_per_cycle = max_events_per_cycle
        self.max_open_fraction = max_open_fraction
        self.max_expected_return = max_expected_return
        self.station_bias: dict[str, tuple[Decimal, Decimal]] = {}
        self._books = books
        self._notify = notify or (lambda _: None)
        self._client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        self._owns_client = client is None
        self._taker_fee = taker_fee or (lambda shares, price: Decimal("0.05") * price * (1 - price) * shares)
        self.ledger = DistLedger(budget=budget, cash=budget)
        self.last_cycle_at: datetime | None = None
        self.last_error: str | None = None
        self.last_candidates = 0
        self.last_events = 0

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ------------------------------------------------------------------ cycle
    async def cycle(
        self,
        now: datetime,
        markets: Iterable[BinMarket],
        forecast_for: Callable[[str, date], EnsembleExtremeForecast | None],
        extrema_for: Callable[[str, str, date], StationExtrema | None],
    ) -> dict[str, int]:
        if self.ledger.started_at is None:
            self.ledger.started_at = now
        stats = {"entered": 0, "exited": 0}
        by_event: dict[tuple[str, date, str], list[tuple[BinMarket, Decimal]]] = {}
        probabilities: dict[str, Decimal] = {}
        for market in markets:
            local_today = now.astimezone(_zone(market.timezone)).date()
            extrema = (
                extrema_for(market.station_id, market.timezone, market.local_date)
                if market.local_date == local_today
                else None
            )
            p = bin_probability(
                forecast_for(market.station_id, market.local_date),
                market.represented,
                extrema,
                self.station_bias.get(market.station_id),
            )
            if p is None:
                continue
            probabilities[market.token_id] = p
            by_event.setdefault(market.event_key, []).append((market, p))
        self.last_events = len(by_event)

        # ---- exits first (frees budget)
        stats["exited"] += await self._manage_exits(now, probabilities)

        # ---- entries
        candidates: list[tuple[BinMarket, Decimal]] = []
        for key, bins in by_event.items():
            if str(key) in self.ledger.entered_events:
                continue
            ranked = sorted(bins, key=lambda item: -item[1])[: self.max_bins_per_event]
            for market, p in ranked:
                if p >= self.min_probability and market.token_id not in self.ledger.positions:
                    candidates.append((market, p))
        self.last_candidates = len(candidates)
        if candidates:
            books = await self._books([m.token_id for m, _ in candidates])
            per_event: dict[tuple[str, date, str], list[tuple[BinMarket, Decimal]]] = {}
            for market, p in candidates:
                per_event.setdefault(market.event_key, []).append((market, p))
            # Best-priced events first (highest expected return on the top bin),
            # a few per cycle, and only while open cost stays under the cap.
            def _score(
                item: tuple[tuple[str, date, str], list[tuple[BinMarket, Decimal]]],
            ) -> Decimal:
                bins = item[1]
                best = Decimal(0)
                for market, p in bins:
                    book = books.get(market.token_id)
                    if book is not None and book.best_ask:
                        best = max(best, p / book.best_ask - 1)
                return -best

            events_this_cycle = 0
            for key, bins in sorted(per_event.items(), key=_score):
                if events_this_cycle >= self.max_events_per_cycle:
                    break
                open_cost = sum(p.cost for p in self.ledger.positions.values())
                if open_cost >= self.ledger.budget * self.max_open_fraction:
                    self.ledger.skipped_budget += 1
                    break
                entered = self._enter_event(now, key, bins, books)
                if entered:
                    events_this_cycle += 1
                stats["entered"] += entered
        self.last_cycle_at = now
        return stats

    def _enter_event(
        self, now: datetime, key: tuple[str, date, str], bins: list[tuple[BinMarket, Decimal]],
        books: dict[str, LocalOrderBook],
    ) -> int:
        total_p = sum(p for _, p in bins)
        entered = 0
        for market, p in bins:
            book = books.get(market.token_id)
            if book is None or book.best_ask is None:
                self.ledger.skipped_depth += 1
                continue
            ask = book.best_ask
            if ask > self.max_entry_price:
                self.ledger.skipped_price += 1
                continue
            expected_return = p / ask - 1
            if expected_return < self.min_expected_return:
                self.ledger.skipped_return += 1
                continue
            if expected_return > self.max_expected_return:
                # The market disagrees with us by an order of magnitude:
                # treat our number as the suspect one.
                self.ledger.skipped_too_good += 1
                continue
            target = min(self.max_position_notional, self.event_budget * p / total_p)
            depth = book.ask_depth_at_or_below(min(self.max_entry_price, ask + Decimal("0.03")))
            shares = min(target / ask, depth)
            if shares * ask < self.min_notional:
                self.ledger.skipped_depth += 1
                continue
            fill_price = book.average_buy_price(shares) or ask
            cost = shares * fill_price + self._taker_fee(shares, fill_price)
            if cost > self.ledger.cash:
                self.ledger.skipped_budget += 1
                continue
            self.ledger.cash -= cost
            self.ledger.positions[market.token_id] = DistPosition(
                token_id=market.token_id, market_id=market.market_id, condition_id=market.condition_id,
                title=market.title, city=market.city, station_id=market.station_id, local_date=market.local_date,
                kind=market.represented.kind, shares=shares, cost=cost, avg_price=cost / shares,
                probability_at_entry=p, opened_at=now, last_probability=p,
            )
            self.ledger.trades.append(DistTrade(
                token_id=market.token_id, title=market.title, city=market.city, side="BUY", shares=shares,
                price=fill_price, pnl=None, probability=p, at=now, reason="distribution_entry",
            ))
            self._notify(
                "🎯 <b>DISTRIBUCIÓN · compra</b>\n"
                f"🌎 <b>{escape(market.title)}</b>\n"
                f"prob. modelo <b>{p:.0%}</b> · pagado {fill_price:.3f} · retorno esperado +{expected_return:.0%}\n"
                f"{shares:.2f} acciones · ${shares * fill_price:.2f}"
            )
            entered += 1
        if entered:
            self.ledger.entered_events[str(key)] = now.isoformat()
        return entered

    async def _manage_exits(self, now: datetime, probabilities: dict[str, Decimal]) -> int:
        if not self.ledger.positions:
            return 0
        books = await self._books(list(self.ledger.positions))
        exited = 0
        for token_id, pos in list(self.ledger.positions.items()):
            p = probabilities.get(token_id, pos.last_probability)
            pos.last_probability = p
            book = books.get(token_id)
            if book is None or (bid := book.best_bid) is None:
                continue
            reason = None
            if bid >= self.take_profit_bid:
                reason = "take_profit"
            elif bid >= p + self.overpriced_margin and bid > pos.avg_price:
                reason = "overpriced_vs_model"
            elif p <= self.cut_probability and bid >= Decimal("0.02"):
                reason = "cut_dying_bin"
            if reason is None:
                continue
            depth = book.bid_depth_at_or_above(max(Decimal("0.01"), bid - Decimal("0.05")))
            shares = min(pos.shares, depth)
            if shares <= 0:
                continue
            proceeds = shares * bid - self._taker_fee(shares, bid)
            allocated = pos.cost * shares / pos.shares
            pnl = proceeds - allocated
            self._close(pos, shares, bid, pnl, now, reason, p)
            exited += 1
        return exited

    def _close(self, pos: DistPosition, shares: Decimal, price: Decimal, pnl: Decimal, now: datetime, reason: str, p: Decimal) -> None:
        allocated = pos.cost * shares / pos.shares
        self.ledger.cash += allocated + pnl
        self.ledger.realized_pnl += pnl
        hold_hours = (now - pos.opened_at).total_seconds() / 3600
        self.ledger.trades.append(DistTrade(
            token_id=pos.token_id, title=pos.title, city=pos.city, side="SELL" if reason not in ("resolved_win", "resolved_loss") else "SETTLE",
            shares=shares, price=price, pnl=pnl, probability=p, at=now, reason=reason, hold_hours=hold_hours,
        ))
        pos.shares -= shares
        pos.cost -= allocated
        if pos.shares <= Decimal("0.0001"):
            del self.ledger.positions[pos.token_id]
        icon = "✅" if pnl >= 0 else "🔴"
        self._notify(
            f"🎯{icon} <b>DISTRIBUCIÓN · {escape(_reason_label(reason))}</b>\n"
            f"🌎 <b>{escape(pos.title)}</b>\n"
            f"entrada {pos.avg_price:.3f} → salida {price:.3f} · prob. ahora {p:.0%} · {hold_hours:.1f} h\n"
            f"P&amp;L <b>{pnl:+.2f}</b>"
        )

    # ------------------------------------------------------------- settlement
    async def settle_resolved(self, now: datetime) -> int:
        settled = 0
        for pos in list(self.ledger.positions.values()):
            local_now = now.astimezone(_zone_for(pos))
            if local_now.date() <= pos.local_date:
                continue  # the market day is not over yet
            try:
                r = await self._client.get(
                    f"https://gamma-api.polymarket.com/markets/{pos.market_id}"
                )
                r.raise_for_status()
                payload = r.json()
                if not isinstance(payload, dict):
                    continue
                resolution = parse_market_resolution(payload, pos.market_id)
            except (httpx.HTTPError, ValueError):
                continue
            px = resolution.outcome_prices.get("yes")
            if resolution.resolved and px is not None:
                won = px >= Decimal("0.999")
                value = pos.shares if won else Decimal(0)
                self._close(pos, pos.shares, Decimal(1) if won else Decimal(0), value - pos.cost, now,
                            "resolved_win" if won else "resolved_loss", Decimal(1) if won else Decimal(0))
                settled += 1
        return settled

    # -------------------------------------------------------------- reporting
    def metrics(self) -> dict[str, Any]:
        closed = [t for t in self.ledger.trades if t.pnl is not None]
        wins = [t.pnl for t in closed if t.pnl is not None and t.pnl > 0]
        losses = [t.pnl for t in closed if t.pnl is not None and t.pnl < 0]
        return {
            "dist_cash": float(self.ledger.cash),
            "dist_budget": float(self.ledger.budget),
            "dist_open_positions": len(self.ledger.positions),
            "dist_open_cost": float(sum(p.cost for p in self.ledger.positions.values())),
            "dist_realized_pnl": float(self.ledger.realized_pnl),
            "dist_closed": len(closed),
            "dist_wins": len(wins),
            "dist_losses": len(losses),
            "dist_avg_win": float(sum(wins, Decimal(0)) / len(wins)) if wins else None,
            "dist_avg_loss": float(sum(losses, Decimal(0)) / len(losses)) if losses else None,
            "dist_events_entered": len(self.ledger.entered_events),
            "dist_last_events": self.last_events,
            "dist_last_candidates": self.last_candidates,
            "dist_skipped_price": self.ledger.skipped_price,
            "dist_skipped_return": self.ledger.skipped_return,
            "dist_skipped_depth": self.ledger.skipped_depth,
            "dist_skipped_budget": self.ledger.skipped_budget,
            "dist_skipped_too_good": self.ledger.skipped_too_good,
            "dist_station_bias_count": len(self.station_bias),
            "dist_last_cycle_at": self.last_cycle_at.isoformat() if self.last_cycle_at else None,
            "dist_last_error": self.last_error,
            "dist_started_at": self.ledger.started_at.isoformat() if self.ledger.started_at else None,
        }


def _reason_label(reason: str) -> str:
    return {
        "take_profit": "toma de ganancia",
        "overpriced_vs_model": "mercado sobrepagó",
        "cut_dying_bin": "corte de bin muerto",
        "resolved_win": "resuelta ganada",
        "resolved_loss": "resuelta perdida",
    }.get(reason, reason)


def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name or "UTC")


_POS_ZONES: dict[str, str] = {}


def _zone_for(pos: DistPosition) -> ZoneInfo:
    return _zone(_POS_ZONES.get(pos.station_id, "UTC"))


def register_station_zone(station_id: str, timezone: str) -> None:
    _POS_ZONES[station_id] = timezone
