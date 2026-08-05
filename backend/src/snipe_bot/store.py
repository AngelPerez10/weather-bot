from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any, Literal
from zoneinfo import ZoneInfo

from snipe_bot.models import ClosedTrip, Fill, Position, SignalRow


# Treat amounts that round to $0.00 as flat rather than a win/loss.
FLAT_PNL_EPS_USD = 0.005

# Calendar / daily PnL follows Mexico local days (es-MX dashboard), not UTC.
try:
    PNL_TZ = ZoneInfo("America/Mexico_City")
except Exception:  # pragma: no cover - Windows without tzdata
    PNL_TZ = timezone(timedelta(hours=-6))


def _day_key(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=PNL_TZ).strftime("%Y-%m-%d")


def _result_for_pnl(pnl: float) -> Literal["win", "loss", "flat"]:
    if abs(pnl) < FLAT_PNL_EPS_USD:
        return "flat"
    return "win" if pnl > 0 else "loss"


class PaperStore:
    def __init__(self, path: Path | str, bank_usd: float, *, fee_bps: float = 0.0) -> None:
        self.path = Path(path)
        self.fee_bps = fee_bps
        self.status: Literal["running", "paused", "stopped"] = "stopped"
        self.bank_usd = bank_usd
        self.fees_paid = 0.0
        self.realized_pnl = 0.0
        self.equity_high_water = bank_usd
        self.positions: dict[tuple[str, str], Position] = {}
        self.closed_trips_list: list[ClosedTrip] = []
        self.daily_realized: dict[str, float] = {}
        self.daily_at: dict[str, int] = {}
        self.curve: list[dict[str, Any]] = []
        self.last_ts = 0
        self.wins = 0
        self.losses = 0
        self.sells = 0
        self._signals: list[SignalRow] = []
        self._signals_max = 200
        self._revision = 0
        self._file_revision = 0
        self._deferred_writes = False
        self._change_callback: Callable[[], None] | None = None

        if self.path.exists():
            self._load()
        else:
            self.save()

    def _position_key(self, market_id: str, outcome: str) -> tuple[str, str]:
        return market_id, outcome

    def open_positions(self) -> list[Position]:
        return [position for position in self.positions.values() if position.status == "open"]

    def closed_trips(self) -> list[ClosedTrip]:
        return list(self.closed_trips_list)

    def deployed_usd(self) -> float:
        return sum(position.cost_basis_usd for position in self.open_positions())

    def trade_record(self) -> dict[str, int]:
        return {"wins": self.wins, "losses": self.losses, "sells": self.sells}

    def pnl_history(self) -> dict[str, Any]:
        # Always derive day buckets from trip timestamps so calendar days stay
        # aligned with Mexico local time even if persisted maps are stale.
        self._rebuild_daily_buckets()
        return {
            "daily": dict(self.daily_realized),
            "at": dict(self.daily_at),
            "last_ts": self.last_ts,
            "curve": list(self.curve),
        }

    def record_signal(self, signal: SignalRow) -> None:
        self._signals.append(signal)
        if len(self._signals) > self._signals_max:
            self._signals = self._signals[-self._signals_max :]

    def recent_signals(self, limit: int = 40) -> list[SignalRow]:
        if limit <= 0:
            return []
        return list(reversed(self._signals[-limit:]))

    def _position_unrealized(self, position: Position) -> float:
        mark = position.mark if position.mark is not None else position.avg_price
        return (mark - position.avg_price) * position.shares

    def equity_metrics(self) -> dict[str, float]:
        unrealized_pnl = sum(self._position_unrealized(position) for position in self.open_positions())
        deployed = self.deployed_usd()
        equity = self.bank_usd + self.realized_pnl + unrealized_pnl
        drawdown_usd = max(0.0, self.equity_high_water - equity)
        drawdown_pct = (drawdown_usd / self.equity_high_water * 100.0) if self.equity_high_water else 0.0
        return {
            "bank_usd": self.bank_usd,
            "realized_pnl": self.realized_pnl,
            "unrealized_pnl": unrealized_pnl,
            "net_pnl": self.realized_pnl + unrealized_pnl,
            "equity": equity,
            "cash_available": self.bank_usd + self.realized_pnl - deployed,
            "deployed_usd": deployed,
            "fees_paid": self.fees_paid,
            "equity_high_water": self.equity_high_water,
            "drawdown_usd": drawdown_usd,
            "drawdown_pct": drawdown_pct,
        }

    def record_buy(
        self,
        *,
        market_id: str,
        token_id: str,
        outcome: str,
        title: str,
        category: str,
        price: float,
        notional_usd: float,
        ts: int,
        event_slug: str | None = None,
        fee_usd: float | None = None,
    ) -> Position:
        shares = notional_usd / price
        applied_fee_usd = (
            max(0.0, float(fee_usd))
            if fee_usd is not None
            else notional_usd * self.fee_bps / 10_000.0
        )
        fill = Fill(
            market_id=market_id,
            token_id=token_id,
            outcome=outcome,
            price=price,
            shares=shares,
            notional_usd=notional_usd,
            fee_usd=applied_fee_usd,
            ts=ts,
        )
        key = self._position_key(market_id, outcome)
        position = self.positions.get(key)
        if position is None or position.status != "open":
            position = Position(
                market_id=market_id,
                token_id=token_id,
                outcome=outcome,
                title=title,
                category=category,
                shares=shares,
                avg_price=price,
                cost_basis_usd=notional_usd,
                fees_usd=applied_fee_usd,
                fills=[fill],
                opened_ts=ts,
                status="open",
                mark=price,
                event_slug=event_slug,
            )
            self.positions[key] = position
        else:
            total_shares = position.shares + shares
            total_cost = position.cost_basis_usd + notional_usd
            position.shares = total_shares
            position.cost_basis_usd = total_cost
            position.avg_price = total_cost / total_shares if total_shares else price
            position.mark = price
            if event_slug:
                position.event_slug = event_slug
            position.fees_usd += applied_fee_usd
            position.fills.append(fill)

        self.fees_paid += applied_fee_usd
        self.last_ts = max(self.last_ts, ts)
        self.save()
        return position

    def record_redeem(
        self,
        *,
        market_id: str,
        outcome: str,
        payout: float,
        ts: int,
    ) -> dict[str, Any]:
        key = self._position_key(market_id, outcome)
        position = self.positions.get(key)
        if position is None or position.status != "open":
            raise KeyError(f"No open position for {market_id!r} / {outcome!r}")

        proceeds = position.shares * payout
        pnl = proceeds - position.cost_basis_usd - position.fees_usd
        result = _result_for_pnl(pnl)
        trip = ClosedTrip(
            market_id=position.market_id,
            token_id=position.token_id,
            outcome=position.outcome,
            title=position.title,
            category=position.category,
            shares=position.shares,
            entry_avg=position.avg_price,
            exit_price=payout,
            pnl=pnl,
            result=result,
            opened_ts=position.opened_ts,
            closed_ts=ts,
            fees_usd=position.fees_usd,
        )
        position.status = "closed"
        del self.positions[key]

        self.closed_trips_list.append(trip)
        self.realized_pnl += pnl
        self.sells += 1
        if result == "win":
            self.wins += 1
        elif result == "loss":
            self.losses += 1

        day = _day_key(ts)
        self.daily_realized[day] = self.daily_realized.get(day, 0.0) + pnl
        self.daily_at[day] = ts
        self.curve.append(
            {
                "ts": ts,
                "pnl": pnl,
                "cumulative": self.realized_pnl,
                "day": day,
                "outcome": outcome,
                "market_id": market_id,
            }
        )
        self.last_ts = max(self.last_ts, ts)

        metrics = self.equity_metrics()
        self.equity_high_water = max(self.equity_high_water, metrics["equity"])
        self.save()
        return trip.to_dict()

    def _payload(self) -> dict[str, Any]:
        return {
            "bank_usd": self.bank_usd,
            "status": self.status,
            "fee_bps": self.fee_bps,
            "fees_paid": self.fees_paid,
            "realized_pnl": self.realized_pnl,
            "equity_high_water": self.equity_high_water,
            "positions": {f"{market_id}:{outcome}": position.to_dict() for (market_id, outcome), position in self.positions.items()},
            "closed_trips": [trip.to_dict() for trip in self.closed_trips_list],
            "daily_realized": self.daily_realized,
            "daily_at": self.daily_at,
            "curve": self.curve,
            "last_ts": self.last_ts,
            "wins": self.wins,
            "losses": self.losses,
            "sells": self.sells,
        }

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def file_revision(self) -> int:
        return self._file_revision

    @property
    def persistence_dirty(self) -> bool:
        return self._revision > self._file_revision

    def set_deferred_writes(self, enabled: bool) -> None:
        self._deferred_writes = enabled

    def set_change_callback(self, callback: Callable[[], None] | None) -> None:
        self._change_callback = callback

    def persistence_snapshot(self) -> tuple[int, str]:
        return self._revision, json.dumps(self._payload(), separators=(",", ":"))

    def flush_serialized(self, revision: int, serialized: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, self.path)
        self._file_revision = max(self._file_revision, revision)

    def flush(self) -> None:
        if not self.persistence_dirty:
            return
        revision, serialized = self.persistence_snapshot()
        self.flush_serialized(revision, serialized)

    def save(self) -> None:
        self._revision += 1
        callback = self._change_callback
        if callback is not None:
            callback()
        if self._deferred_writes:
            return
        revision, serialized = self.persistence_snapshot()
        self.flush_serialized(revision, serialized)

    def _load(self) -> None:
        with self.path.open(encoding="utf-8") as handle:
            payload = json.load(handle)

        self.bank_usd = float(payload["bank_usd"])
        self.status = payload.get("status", "stopped")
        self.fee_bps = float(payload.get("fee_bps", 0.0))
        self.fees_paid = float(payload.get("fees_paid", 0.0))
        self.realized_pnl = float(payload.get("realized_pnl", 0.0))
        self.equity_high_water = float(payload.get("equity_high_water", self.bank_usd))
        self.daily_realized = {key: float(value) for key, value in payload.get("daily_realized", {}).items()}
        self.daily_at = {key: int(value) for key, value in payload.get("daily_at", {}).items()}
        self.curve = list(payload.get("curve", []))
        self.last_ts = int(payload.get("last_ts", 0))
        self.wins = int(payload.get("wins", 0))
        self.losses = int(payload.get("losses", 0))
        self.sells = int(payload.get("sells", 0))

        self.positions = {}
        for key, raw_position in payload.get("positions", {}).items():
            market_id, outcome = key.split(":", 1)
            position = Position.from_dict(raw_position)
            self.positions[(market_id, outcome)] = position

        self.closed_trips_list = [ClosedTrip.from_dict(trip) for trip in payload.get("closed_trips", [])]

        # Rebuild counters from realized PnL so older state files that marked
        # every positive payout as a win are corrected on load.
        wins = 0
        losses = 0
        changed = False
        for trip in self.closed_trips_list:
            result = _result_for_pnl(trip.pnl)
            if trip.result != result:
                trip.result = result
                changed = True
            if result == "win":
                wins += 1
            elif result == "loss":
                losses += 1
        if (self.wins, self.losses) != (wins, losses):
            self.wins = wins
            self.losses = losses
            changed = True
        if self._rebuild_daily_buckets():
            changed = True
        if changed:
            self.save()

    def _rebuild_daily_buckets(self) -> bool:
        """Recompute day keys in Mexico time (fixes legacy UTC buckets)."""

        daily: dict[str, float] = {}
        daily_at: dict[str, int] = {}
        for trip in self.closed_trips_list:
            day = _day_key(int(trip.closed_ts))
            daily[day] = daily.get(day, 0.0) + float(trip.pnl)
            daily_at[day] = max(daily_at.get(day, 0), int(trip.closed_ts))

        curve_changed = False
        for point in self.curve:
            ts = int(point.get("ts") or 0)
            if not ts:
                continue
            day = _day_key(ts)
            if point.get("day") != day:
                point["day"] = day
                curve_changed = True

        if (
            not curve_changed
            and daily == self.daily_realized
            and daily_at == self.daily_at
        ):
            return False
        self.daily_realized = daily
        self.daily_at = daily_at
        return True
