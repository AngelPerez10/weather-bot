from __future__ import annotations

import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Query

from snipe_bot.compat_state import (
    _empty_decision_calibration,
    _empty_execution_metrics,
    _empty_maker_order_metrics,
    _empty_markout_horizons,
    build_state,
)
from snipe_bot.config import Settings
from snipe_bot.models import ClosedTrip, Position, SignalRow
from snipe_bot.store import PaperStore
from snipe_bot.worker import Worker

_DASH = "—"


def _position_payload(position: Position) -> dict[str, Any]:
    last_entry_ts = position.fills[-1].ts if position.fills else position.opened_ts
    mark = position.mark if position.mark is not None else position.avg_price
    unrealized_pnl = (mark - position.avg_price) * position.shares
    return {
        "market_id": position.market_id,
        "title": position.title,
        "city": _DASH,
        "day": _DASH,
        "token_id": position.token_id,
        "outcome": position.outcome,
        "shares": position.shares,
        "avg_price": position.avg_price,
        "mark": mark,
        "unrealized_pnl": unrealized_pnl,
        "usd_deployed": position.cost_basis_usd,
        "entries": len(position.fills),
        "exits": 0,
        "status": position.status,
        "last_entry_ts": last_entry_ts,
    }


def _closed_trip_payload(trip: ClosedTrip) -> dict[str, Any]:
    return {
        "market_id": trip.market_id,
        "title": trip.title,
        "city": _DASH,
        "day": _DASH,
        "outcome": trip.outcome,
        "pnl": trip.pnl,
        "result": trip.result,
        "shares": trip.shares,
        "entry_avg": trip.entry_avg,
        "exit_price": trip.exit_price,
        "exit_role": trip.exit_role,
        "opened_ts": trip.opened_ts,
        "closed_ts": trip.closed_ts,
    }


def _signal_payload(signal: SignalRow) -> dict[str, Any]:
    return {
        "market_id": signal.market_id,
        "title": signal.title,
        "city": _DASH,
        "day": _DASH,
        "metric": signal.category,
        "outcome": signal.outcome,
        "p50": None,
        "edge": 0.0,
        "ask": signal.ask,
        "p_yes": 0.0,
        "probability": 0.0,
        "score": None,
        "size_usd": signal.size_usd,
        "qualified": signal.qualified,
        "ts": datetime.fromtimestamp(signal.ts, tz=UTC).isoformat(),
    }


def _readiness_payload(store: PaperStore) -> dict[str, Any]:
    return {
        "ready_for_live": False,
        "checks": [],
        "observed_daily_net_usd": 0.0,
        "target_daily_net_usd": 0.0,
        "target_progress": 0.0,
        "bank_usd": store.bank_usd,
    }


def _forward_test_payload(store: PaperStore, worker: Worker) -> dict[str, Any]:
    metrics = store.equity_metrics()
    markout_30m = next(h for h in _empty_markout_horizons() if h["horizon"] == "30m")
    return {
        "generated_ts": int(time.time()),
        "session": {
            "started_ts": 0,
            "age_sec": 0,
            "age_hours": 0.0,
            "observed_days": 0,
        },
        "verdict": "collecting",
        "accounting": {
            "bank_usd": metrics["bank_usd"],
            "equity_usd": metrics["equity"],
            "realized_pnl_usd": metrics["realized_pnl"],
            "unrealized_pnl_usd": metrics["unrealized_pnl"],
            "net_pnl_usd": metrics["net_pnl"],
            "fees_paid_usd": metrics["fees_paid"],
            "deployed_usd": metrics["deployed_usd"],
            "reserved_usd": 0.0,
            "open_markets": len(store.open_positions()),
            "closed_markets": len(store.closed_trips()),
            "official_settlements": store.sells,
            "marked_profit_factor": 0.0,
            "drawdown_pct": metrics["drawdown_pct"],
            "max_drawdown_pct": metrics["drawdown_pct"],
        },
        "execution": {
            **_empty_execution_metrics(),
            "maker_orders": {
                **_empty_maker_order_metrics(),
                "placements_per_hour": 0.0,
                "cancellations_per_hour": 0.0,
                "cancel_to_fill_event_ratio": None,
            },
        },
        "evidence": {
            "actual_fill_markout_30m": markout_30m,
            "hypothetical_unfilled_quote_markout_30m": markout_30m,
            "calibration": _empty_decision_calibration(),
            "warning": "",
        },
        "readiness": {
            "ready_for_live": False,
            "passed_checks": 0,
            "total_checks": 0,
            "checks": [],
        },
        "health": {
            "worker_status": worker.status,
            "mode": "paper",
            "last_cycle_age_sec": None,
        },
        "alerts": [],
    }


def create_app(store: PaperStore, worker: Worker, settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if store.status == "stopped":
            store.status = "paused"
            store.save()
        yield
        await worker.stop()

    app = FastAPI(lifespan=lifespan)

    @app.get("/api/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        return build_state(store, worker, settings)

    @app.get("/api/positions")
    def positions() -> list[dict[str, Any]]:
        return [_position_payload(position) for position in store.open_positions()]

    @app.get("/api/signals")
    def signals(limit: int = Query(default=40, ge=1, le=200)) -> list[dict[str, Any]]:
        return [_signal_payload(signal) for signal in store.recent_signals(limit)]

    @app.get("/api/trades")
    def trades() -> list[dict[str, Any]]:
        trips = store.closed_trips()
        return [_closed_trip_payload(trip) for trip in reversed(trips)]

    @app.get("/api/pnl/history")
    def pnl_history() -> dict[str, Any]:
        return store.pnl_history()

    @app.post("/api/control/start")
    async def control_start() -> dict[str, str]:
        worker.start()
        return {"status": store.status}

    @app.post("/api/control/pause")
    async def control_pause() -> dict[str, str]:
        worker.pause()
        return {"status": store.status}

    @app.get("/api/orders")
    def orders() -> list[Any]:
        return []

    @app.get("/api/events")
    def events(limit: int = Query(default=80, ge=1, le=500)) -> list[Any]:
        return []

    @app.get("/api/readiness")
    def readiness() -> dict[str, Any]:
        return _readiness_payload(store)

    @app.get("/api/forward-test")
    def forward_test() -> dict[str, Any]:
        return _forward_test_payload(store, worker)

    return app
