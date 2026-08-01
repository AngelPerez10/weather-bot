from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from snipe_bot.models import ClosedTrip, Fill, Position, SignalRow


def _day_key(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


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
    ) -> Position:
        shares = notional_usd / price
        fee_usd = notional_usd * self.fee_bps / 10_000.0
        fill = Fill(
            market_id=market_id,
            token_id=token_id,
            outcome=outcome,
            price=price,
            shares=shares,
            notional_usd=notional_usd,
            fee_usd=fee_usd,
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
                fees_usd=fee_usd,
                fills=[fill],
                opened_ts=ts,
                status="open",
                mark=price,
            )
            self.positions[key] = position
        else:
            total_shares = position.shares + shares
            total_cost = position.cost_basis_usd + notional_usd
            position.shares = total_shares
            position.cost_basis_usd = total_cost
            position.avg_price = total_cost / total_shares if total_shares else price
            position.mark = price
            position.fees_usd += fee_usd
            position.fills.append(fill)

        self.fees_paid += fee_usd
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
        result: Literal["win", "loss"] = "win" if payout > 0 else "loss"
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
        else:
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

    def save(self) -> None:
        payload = {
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, self.path)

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
