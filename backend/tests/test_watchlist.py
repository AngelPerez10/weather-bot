from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from snipe_bot.api import create_app
from snipe_bot.config import Settings
from snipe_bot.store import PaperStore
from snipe_bot.watchlist import SportsWatchlist, extract_polymarket_slug
from snipe_bot.worker import Worker


def test_extract_polymarket_event_slug():
    assert extract_polymarket_slug("https://polymarket.com/event/arsenal-vs-girona/arsenal-total") == "arsenal-vs-girona"
    assert extract_polymarket_slug("arsenal-vs-girona") == "arsenal-vs-girona"
    assert extract_polymarket_slug("Arsenal vs Girona") is None


def test_watchlist_persists_and_rejects_duplicates(tmp_path: Path):
    path = tmp_path / "watch.json"
    watch = SportsWatchlist(path)
    first = watch.add("Arsenal vs Girona")
    try:
        watch.add(" arsenal  vs  girona ")
        raise AssertionError("expected duplicate rejection")
    except ValueError as exc:
        assert "ya está" in str(exc).casefold()
    assert SportsWatchlist(path).items()[0]["query"] == "Arsenal vs Girona"
    assert watch.remove(first["id"]) is True


def test_watchlist_rejects_same_slug_via_url(tmp_path: Path):
    path = tmp_path / "watch.json"
    watch = SportsWatchlist(path)
    watch.add("https://polymarket.com/es/sports/mex/mex-atl-mon1-2026-08-01")
    try:
        watch.add("mex-atl-mon1-2026-08-01")
        raise AssertionError("expected slug duplicate rejection")
    except ValueError as exc:
        assert "ya está" in str(exc).casefold()
    assert len(watch.items()) == 1


def test_watchlist_api(tmp_path: Path):
    store = PaperStore(tmp_path / "state.json", bank_usd=1000)
    settings = Settings(state_path=tmp_path / "state.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    client = TestClient(create_app(store, worker, settings))
    created = client.post("/api/watchlist", json={"query": "Arsenal vs Girona"}).json()
    assert created["query"] == "Arsenal vs Girona"
    assert client.get("/api/watchlist").json()[0]["id"] == created["id"]
    duplicate = client.post("/api/watchlist", json={"query": "Arsenal vs Girona"})
    assert duplicate.status_code == 409
    assert "ya está" in duplicate.json()["detail"].casefold()
    assert client.delete(f"/api/watchlist/{created['id']}").json() == {"removed": True}


def test_watchlist_api_enforces_capacity(tmp_path: Path):
    store = PaperStore(tmp_path / "state.json", bank_usd=1000)
    settings = Settings(
        state_path=tmp_path / "state.json",
        watchlist_path=tmp_path / "watch.json",
        sports_watchlist_max=1,
    )
    worker = Worker(store, settings, client=AsyncMock())
    client = TestClient(create_app(store, worker, settings))

    assert client.post("/api/watchlist", json={"query": "Partido uno"}).status_code == 200
    full = client.post("/api/watchlist", json={"query": "Partido dos"})

    assert full.status_code == 400
    assert "máximo 1" in full.json()["detail"]
