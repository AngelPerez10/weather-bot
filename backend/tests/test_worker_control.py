from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from snipe_bot.config import Settings
from snipe_bot.store import PaperStore
from snipe_bot.strategy import CycleResult
from snipe_bot.worker import Worker


@pytest.mark.asyncio
async def test_worker_start_pause_toggles_status(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(poll_sec=0.05)
    worker = Worker(store, settings, client=AsyncMock())
    cycle_result = CycleResult(considered=2, signals=1, trades=0, exits=1)

    with patch("snipe_bot.worker.run_cycle", new=AsyncMock(return_value=cycle_result)) as mock_run:
        worker.start()
        assert worker.status == "running"
        assert store.status == "running"

        await asyncio.sleep(0.12)
        assert mock_run.call_count >= 1
        assert worker.last_cycle is not None
        assert worker.last_cycle["considered"] == 2
        assert worker.last_cycle["exits"] == 1
        assert "timings_ms" in worker.last_cycle
        assert "ts" in worker.last_cycle

        worker.pause()
        assert worker.status == "paused"
        assert store.status == "paused"

        calls_before = mock_run.call_count
        await asyncio.sleep(0.12)
        assert mock_run.call_count > calls_before

        await worker.stop()


@pytest.mark.asyncio
async def test_worker_resume_after_pause(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(poll_sec=0.05)
    worker = Worker(store, settings, client=AsyncMock())

    with patch("snipe_bot.worker.run_cycle", new=AsyncMock(return_value=CycleResult())):
        worker.start()
        await asyncio.sleep(0.06)
        worker.pause()
        assert worker.status == "paused"

        worker.start()
        assert worker.status == "running"
        assert store.status == "running"

        await worker.stop()


def test_worker_removes_finished_watchlist_match(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    watched = worker.add_sports_watch("finished-match")
    result = CycleResult(
        watchlist_matches=[{"watchlist_ids": [watched["id"]], "ended": True}],
    )

    assert worker._remove_finished_sports(result) == 1
    assert worker.sports_watchlist() == []


def test_worker_publishes_goal_score_before_trading_cycle(tmp_path: Path):
    store = PaperStore(tmp_path / "goal.json", bank_usd=1000.0)
    worker = Worker(store, Settings(), client=AsyncMock())
    worker._last_cycle = {
        "watchlist_matches": [
            {
                "event_slug": "alpha-beta",
                "title": "Alpha FC vs Beta FC",
                "home_team": "Alpha FC",
                "away_team": "Beta FC",
                "score": "0-0",
            }
        ],
        "trigger": "scheduled",
    }
    worker._sportradar_feed = Mock()
    worker._sportradar_feed.health.return_value = {
        "last_goal_score": "1-0",
        "last_goal_home": "Alpha FC",
        "last_goal_away": "Beta FC",
        "last_goal_team": "Alpha FC",
    }

    worker._publish_external_goal_to_dashboard("sportradar_goal")

    assert worker.last_cycle["watchlist_matches"][0]["score"] == "1-0"
    assert worker.last_cycle["watchlist_matches"][0]["goal_recent"] is True
    assert worker.last_cycle["trigger"] == "sportradar_goal"


def test_worker_does_not_remove_manual_match_from_gamma_terminal_hint(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    watched = worker.add_sports_watch("atlas-monterrey")
    discovery = Mock()
    discovery.consume_terminal_watch_ids.return_value = {watched["id"]}
    worker._market_discovery = discovery

    assert worker._remove_finished_sports(CycleResult()) == 0
    assert worker.sports_watchlist() == [watched]


def test_worker_removes_old_non_live_match_with_gamma_terminal_hint(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    watched = worker.add_sports_watch("burnley-torino")
    discovery = Mock()
    discovery.consume_terminal_watch_ids.return_value = {watched["id"]}
    worker._market_discovery = discovery
    result = CycleResult(
        watchlist_matches=[
            {
                "watchlist_ids": [watched["id"]],
                "ended": False,
                "live": False,
                "start_time": "2020-01-01T12:00:00+00:00",
            }
        ]
    )

    assert worker._remove_finished_sports(result) == 1
    assert worker.sports_watchlist() == []


def test_worker_removes_stale_post_kickoff_match_without_gamma_hint(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    watched = worker.add_sports_watch("djurgarden-vasteraas")
    result = CycleResult(
        watchlist_matches=[
            {
                "watchlist_ids": [watched["id"]],
                "ended": False,
                "live": False,
                "period": None,
                "start_time": "2020-01-01T12:00:00+00:00",
            }
        ]
    )

    assert worker._remove_finished_sports(result) == 1
    assert worker.sports_watchlist() == []


def test_worker_wakes_at_exact_goal_confirmation_deadline(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(
        state_path=tmp_path / "s.json",
        watchlist_path=tmp_path / "watch.json",
        poll_sec=0.20,
        sports_goal_confirmation_seconds=0.10,
    )
    worker = Worker(store, settings, client=AsyncMock())
    feed = Mock()
    feed.goal_age_ms.return_value = 60.0
    worker._sportradar_feed = feed

    assert worker._goal_confirmation_timeout(0.20) == pytest.approx(0.04)


@pytest.mark.asyncio
async def test_worker_labels_confirmation_deadline_as_fast_lane(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    worker._goal_confirmation_delay = Mock(return_value=0.001)

    assert await worker._wait_for_goal_trigger(0.20) == "goal_confirmation"


@pytest.mark.asyncio
async def test_worker_wakes_immediately_on_clob_reopen(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    clob = Mock()
    clob.wait_for_update = AsyncMock(return_value=True)
    worker._clob_feed = clob
    sports = Mock()
    sports.goal_age_ms.return_value = 500.0
    sports.wait_for_goal = AsyncMock(return_value=False)
    sports.consume_goal_signal.return_value = False
    worker._sports_feed = sports

    assert await worker._wait_for_goal_trigger(0.20) == "clob_update"


def test_clob_wakeup_is_disabled_outside_goal_window(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    sports = Mock()
    sports.goal_age_ms.return_value = settings.sports_goal_window_seconds * 1000.0 + 1.0
    worker._sports_feed = sports

    assert worker._goal_retry_active() is False


def test_worker_can_promote_kickoff_goal_into_hot_lane(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(
        state_path=tmp_path / "s.json",
        watchlist_path=tmp_path / "watch.json",
        kickoff_hot_lane_enabled=True,
    )
    worker = Worker(store, settings, client=AsyncMock())
    snapshot = Mock()
    kickoff = Mock()
    kickoff.consume_goal_signal.return_value = True
    kickoff.recent_goal_snapshots.return_value = [snapshot]
    worker._kickoff_shadow = kickoff
    sports = Mock()
    sports.consume_goal_signal.return_value = False
    worker._sports_feed = sports

    assert worker._consume_goal_trigger() == "kickoff_goal"
    sports.seed_snapshot.assert_called_once_with(snapshot)


def test_worker_reports_rolling_latency_percentiles(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(state_path=tmp_path / "s.json", watchlist_path=tmp_path / "watch.json")
    worker = Worker(store, settings, client=AsyncMock())
    worker._cycle_latencies_ms.extend([1.0, 2.0, 3.0, 20.0])
    worker._goal_reactions_ms.extend([5.0, 10.0])

    health = worker.performance_health()

    assert health["cycle_ms"]["samples"] == 4
    assert health["cycle_ms"]["p95"] == 20.0
    assert health["goal_to_cycle_ms"]["p50"] == 5.0
