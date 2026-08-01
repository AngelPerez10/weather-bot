from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from snipe_bot.api import create_app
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


def test_health_and_state_shape(client: TestClient):
    assert client.get("/api/health").json()["ok"] is True
    body = client.get("/api/state").json()
    assert body["mode"] == "paper"
    assert body["strategy"] == "certainty_snipe_v1"
    assert body["bank_usd"] == 1000
    assert "execution_metrics" in body
    assert body["wins"] == 0
    assert body["execution_attribution"] == {}
    assert body["rival_monitor"] is False
    assert body["status"] == "paused"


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
        category="crypto_updown",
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


def test_signals_and_stubs(client: TestClient, tmp_path: Path):
    store = PaperStore(tmp_path / "s2.json", bank_usd=1000.0)
    store.record_signal(
        SignalRow(
            market_id="m1",
            title="Test",
            outcome="YES",
            category="crypto_updown",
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
    forward = api_client.get("/api/forward-test").json()
    assert forward["verdict"] == "collecting"
