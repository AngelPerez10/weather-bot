from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from snipe_bot.api import _live_sports_signature, create_app
from snipe_bot.config import Settings
from snipe_bot.models import SignalRow
from snipe_bot.store import PaperStore
from snipe_bot.worker import Worker


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.status = "paused"
    settings = Settings()
    worker = Worker(store, settings, client=AsyncMock())
    app = create_app(store, worker, settings)
    return TestClient(app)


def test_state_includes_arbitrage_monitor(client: TestClient):
    response = client.get("/api/state")
    assert response.status_code == 200
    payload = response.json()
    arb = payload["arbitrage_monitor"]
    assert arb["enabled"] is True
    assert arb["scans"] >= 0
    assert "parity_hits" in arb
    assert "neg_risk_hits" in arb
    assert "best_last_scan" in arb


def test_health_and_state_shape(client: TestClient):
    health = client.get("/api/health")
    assert health.json()["ok"] is True
    assert health.headers["cache-control"] == "no-store"
    assert health.headers["x-frame-options"] == "DENY"
    body = client.get("/api/state").json()
    assert body["mode"] == "paper"
    assert body["strategy"] == "certainty_snipe_v1"
    assert body["bank_usd"] == 1000
    assert "execution_metrics" in body
    assert body["wins"] == 0
    assert body["execution_attribution"] == {}
    assert body["rival_monitor"] is False
    assert body["status"] == "paused"


def test_live_sports_snapshot_is_small_and_current(tmp_path: Path):
    store = PaperStore(tmp_path / "live.json", bank_usd=1000.0)
    settings = Settings()
    worker = Worker(store, settings, client=AsyncMock())
    worker._last_cycle = {
        "watchlist_matches": [
            {
                "event_slug": "club-a-club-b",
                "score": "1-0",
                "live": True,
            }
        ],
        "trigger": "sportradar_goal",
        "timings_ms": {"cycle": 22.5},
        "ts": 1_700_000_000,
        "signals": 7,
    }

    payload = TestClient(create_app(store, worker, settings)).get("/api/live-sports").json()
    assert payload["watchlist_matches"][0]["score"] == "1-0"
    assert payload["trigger"] == "sportradar_goal"
    assert "signals" not in payload


def test_live_sports_signature_ignores_countdown_and_provider_churn():
    first = [{"event_slug": "a-b", "score": "1-0", "seconds_to_start": 4, "source": "espn"}]
    churn = [
        {"event_slug": "a-b", "score": "1-0", "seconds_to_start": 3, "source": "flashscore"}
    ]
    goal = [{"event_slug": "a-b", "score": "2-0", "seconds_to_start": 3, "source": "espn"}]
    goal_timestamp = [{"event_slug": "a-b", "score": "1-0", "last_goal_at": 1_700_000_000}]

    assert _live_sports_signature(first) == _live_sports_signature(churn)
    assert _live_sports_signature(first) != _live_sports_signature(goal)
    assert _live_sports_signature(first) != _live_sports_signature(goal_timestamp)


def test_control_start_and_pause(client: TestClient):
    assert client.post("/api/control/start").json()["status"] == "running"
    assert client.get("/api/state").json()["status"] == "running"
    assert client.post("/api/control/pause").json()["status"] == "paused"
    assert client.get("/api/state").json()["status"] == "paused"


def test_positions_trades_and_pnl(client: TestClient, tmp_path: Path):
    store = PaperStore(tmp_path / "t.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="YES",
        title="Test Market",
        category="sports",
        price=0.99,
        notional_usd=25.0,
        ts=1_700_000_000,
    )
    store.record_redeem(market_id="m1", outcome="YES", payout=1.0, ts=1_700_000_100)

    settings = Settings()
    worker = Worker(store, settings, client=AsyncMock())
    api_client = TestClient(create_app(store, worker, settings))

    positions = api_client.get("/api/positions").json()
    assert positions == []

    trades = api_client.get("/api/trades").json()
    assert len(trades) == 1
    assert trades[0]["market_id"] == "m1"
    assert trades[0]["city"] == "—"
    assert trades[0]["result"] == "win"

    pnl = api_client.get("/api/pnl/history").json()
    assert "daily" in pnl
    assert "curve" in pnl
    assert pnl["last_ts"] == 1_700_000_100


def test_positions_expose_strategy_metadata(tmp_path: Path):
    store = PaperStore(tmp_path / "open.json", bank_usd=1000.0)
    store.record_buy(
        market_id="condition-1",
        token_id="yes-token",
        outcome="YES",
        title="Will Alpha win?",
        category="arb_parity",
        price=0.48,
        notional_usd=12.5,
        ts=1_700_000_000,
        event_slug="alpha-event",
    )
    settings = Settings()
    worker = Worker(store, settings, client=AsyncMock())
    api_client = TestClient(create_app(store, worker, settings))

    positions = api_client.get("/api/positions").json()
    assert len(positions) == 1
    assert positions[0]["category"] == "arb_parity"
    assert positions[0]["event_slug"] == "alpha-event"


def test_signals_and_stubs(client: TestClient, tmp_path: Path):
    store = PaperStore(tmp_path / "s2.json", bank_usd=1000.0)
    store.record_signal(
        SignalRow(
            market_id="m1",
            title="Test",
            outcome="YES",
            category="sports",
            ask=0.99,
            size_usd=25.0,
            qualified=True,
            ts=1_700_000_000,
        )
    )
    settings = Settings()
    worker = Worker(store, settings, client=AsyncMock())
    api_client = TestClient(create_app(store, worker, settings))

    signals = api_client.get("/api/signals?limit=40").json()
    assert len(signals) == 1
    assert signals[0]["market_id"] == "m1"
    assert signals[0]["city"] == "—"

    assert api_client.get("/api/orders").json() == []
    assert api_client.get("/api/events").json() == []
    readiness = api_client.get("/api/readiness").json()
    assert readiness["ready_for_live"] is False
    assert any(check["key"] == "geoblock" for check in readiness["checks"])
    forward = api_client.get("/api/forward-test").json()
    assert forward["verdict"] == "collecting"


def test_dashboard_token_protects_mutating_routes(tmp_path: Path):
    store = PaperStore(tmp_path / "secured.json", bank_usd=1000.0)
    store.status = "paused"
    token = "secure-dashboard-token-1234567890"
    settings = Settings(dashboard_token=token)
    worker = Worker(store, settings, client=AsyncMock())
    api_client = TestClient(create_app(store, worker, settings))

    assert api_client.get("/api/state").status_code == 200
    assert api_client.post("/api/control/start").status_code == 401
    assert api_client.post(
        "/api/control/start",
        headers={"X-Dashboard-Token": token},
    ).json()["status"] == "running"
    assert api_client.post(
        "/api/control/pause",
        headers={"Authorization": f"Bearer {token}"},
    ).json()["status"] == "paused"


def test_state_never_exposes_provider_or_database_secrets(tmp_path: Path):
    store = PaperStore(tmp_path / "redacted.json", bank_usd=1000.0)
    secrets = {
        "dashboard_token": "dashboard-secret-1234567890123456",
        "sportradar_api_key": "sportradar-private-value",
        "kickoff_api_key": "kickoff-private-value",
        "database_url": "postgresql://user:password@example.test/database",
    }
    settings = Settings(**secrets)
    worker = Worker(store, settings, client=AsyncMock())
    payload = TestClient(create_app(store, worker, settings)).get("/api/state").json()
    serialized = json.dumps(payload)

    for value in secrets.values():
        assert value not in serialized
