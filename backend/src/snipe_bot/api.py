from __future__ import annotations

import asyncio
import hmac
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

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


def _live_sports_payload(worker: Worker) -> dict[str, Any]:
    """Small dashboard payload dedicated to live match updates."""

    cycle = worker.last_cycle or {}
    return {
        "watchlist_matches": cycle.get("watchlist_matches") or [],
        "trigger": cycle.get("trigger") or "scheduled",
        "timings_ms": cycle.get("timings_ms") or {},
        "ts": cycle.get("ts"),
    }


_LIVE_MATCH_FIELDS = (
    "watchlist_ids",
    "event_slug",
    "title",
    "home_team",
    "away_team",
    "home_logo",
    "away_logo",
    "score",
    "period",
    "elapsed",
    "live",
    "analyzing",
    "entry_block_reason",
    "ended",
    "goal_scorer",
    "goal_team",
    "last_goal_at",
    "goal_recent",
    "goal_confirmation_pending",
    "ready",
    "flashscore_url",
    "polymarket_url",
    "start_time",
    "external_active",
    "open_position_count",
)


def _live_sports_signature(matches: list[dict[str, Any]]) -> str:
    # Ignore server countdown ticks and provider-label churn. The browser owns
    # its countdown; neither change should resend the full match list.
    visible = [
        {key: match.get(key) for key in _LIVE_MATCH_FIELDS}
        for match in matches
    ]
    return json.dumps(visible, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _position_payload(position: Position) -> dict[str, Any]:
    last_entry_ts = position.fills[-1].ts if position.fills else position.opened_ts
    mark = position.mark if position.mark is not None else position.avg_price
    unrealized_pnl = (mark - position.avg_price) * position.shares
    return {
        "market_id": position.market_id,
        "title": position.title,
        "category": position.category,
        "event_slug": position.event_slug,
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
        "external_direction": getattr(signal, "external_direction", None),
        "external_return_bps": getattr(signal, "external_return_bps", None),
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


def _readiness_payload(store: PaperStore, settings: Settings) -> dict[str, Any]:
    checks = [
        {
            "key": "control_boundary",
            "passed": settings.host in {"127.0.0.1", "::1", "localhost"}
            or bool(settings.dashboard_token),
            "detail": "loopback binding or authenticated dashboard control",
        },
        {
            "key": "live_execution_path",
            "passed": False,
            "detail": "authenticated CLOB execution is not implemented",
        },
        {
            "key": "geoblock",
            "passed": False,
            "detail": "blocked:false is required before every live session",
        },
    ]
    return {
        "ready_for_live": False,
        "checks": checks,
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
        worker.start_persistence()
        if store.status == "stopped":
            store.status = "paused"
            store.save()
        elif store.status == "running":
            # Survive a systemd/VPS restart without requiring a browser click.
            # A persisted running state means the operator had explicitly
            # enabled the paper bot before the process went down.
            worker.start()
        yield
        await worker.stop()

    app = FastAPI(
        lifespan=lifespan,
        docs_url="/docs" if settings.api_docs_enabled else None,
        redoc_url="/redoc" if settings.api_docs_enabled else None,
        openapi_url="/openapi.json" if settings.api_docs_enabled else None,
    )

    def require_control_access(request: Request) -> None:
        expected = settings.dashboard_token.strip()
        if not expected:
            return
        supplied = request.headers.get("x-dashboard-token", "").strip()
        authorization = request.headers.get("authorization", "").strip()
        if not supplied and authorization.casefold().startswith("bearer "):
            supplied = authorization[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(
                status_code=401,
                detail="Dashboard authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        return build_state(store, worker, settings)

    @app.get("/api/live-sports")
    def live_sports() -> dict[str, Any]:
        """Fast snapshot used while the event stream reconnects."""

        return _live_sports_payload(worker)

    @app.get("/api/live-sports/stream")
    async def live_sports_stream(request: Request) -> StreamingResponse:
        """Push score changes without polling the complete dashboard state."""

        async def events():
            previous_matches = ""
            last_heartbeat = time.monotonic()
            while not await request.is_disconnected():
                payload = _live_sports_payload(worker)
                # Cycle timestamps change every ~100 ms. Only repaint React
                # when something visible about a watched match changed.
                match_signature = _live_sports_signature(payload["watchlist_matches"])
                if match_signature != previous_matches:
                    previous_matches = match_signature
                    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    yield f"event: sports\ndata: {data}\n\n"
                    last_heartbeat = time.monotonic()
                elif time.monotonic() - last_heartbeat >= 15.0:
                    yield ": keepalive\n\n"
                    last_heartbeat = time.monotonic()
                await asyncio.sleep(0.02)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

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
    async def control_start(_auth: None = Depends(require_control_access)) -> dict[str, str]:
        worker.start()
        return {"status": store.status}

    @app.post("/api/control/pause")
    async def control_pause(_auth: None = Depends(require_control_access)) -> dict[str, str]:
        worker.pause()
        return {"status": store.status}

    @app.get("/api/watchlist")
    def watchlist() -> list[dict[str, Any]]:
        return worker.sports_watchlist()

    @app.post("/api/watchlist")
    def add_watchlist(
        payload: dict[str, Any],
        _auth: None = Depends(require_control_access),
    ) -> dict[str, Any]:
        query = str(payload.get("query") or payload.get("value") or "").strip()
        if not query:
            raise HTTPException(status_code=400, detail="Escribe un partido, slug o URL de Polymarket")
        try:
            return worker.add_sports_watch(query)
        except ValueError as exc:
            message = str(exc)
            status = 409 if "ya está" in message.casefold() else 400
            raise HTTPException(status_code=status, detail=message) from exc

    @app.delete("/api/watchlist/{item_id}")
    def remove_watchlist(
        item_id: str,
        _auth: None = Depends(require_control_access),
    ) -> dict[str, bool]:
        return {"removed": worker.remove_sports_watch(item_id)}

    @app.get("/api/orders")
    def orders() -> list[Any]:
        return []

    @app.get("/api/events")
    def events(limit: int = Query(default=80, ge=1, le=500)) -> list[Any]:
        return []

    @app.get("/api/readiness")
    def readiness() -> dict[str, Any]:
        return _readiness_payload(store, settings)

    @app.get("/api/forward-test")
    def forward_test() -> dict[str, Any]:
        return _forward_test_payload(store, worker)

    return app
