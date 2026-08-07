from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from snipe_bot.config import Settings
from snipe_bot.polymarket import MarketCandidate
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
async def test_slow_shadow_arb_scan_does_not_block_live_cycle(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(poll_sec=0.02, arb_scan_every_sec=60.0)
    worker = Worker(store, settings, client=AsyncMock())
    scan_started = asyncio.Event()
    release_scan = asyncio.Event()

    async def slow_scan(_client):
        scan_started.set()
        await release_scan.wait()

    worker._run_arb_scan = slow_scan
    with patch("snipe_bot.worker.run_cycle", new=AsyncMock(return_value=CycleResult())) as mock_run:
        worker.start()
        await asyncio.wait_for(scan_started.wait(), timeout=0.2)
        await asyncio.sleep(0.09)

        # The score/order heartbeat continues while the exhaustive shadow
        # scan is still waiting on its own network lane.
        assert not release_scan.is_set()
        assert mock_run.call_count >= 3

        release_scan.set()
        await worker.stop()


@pytest.mark.asyncio
async def test_underround_hit_executes_equal_share_binary_package_in_paper(tmp_path: Path):
    store = PaperStore(tmp_path / "arb.json", bank_usd=1000.0)
    settings = Settings(
        arb_paper_execution_enabled=True,
        arb_paper_order_latency_ms=0.0,
        arb_shadow_notional_usd=25.0,
    )
    worker = Worker(store, settings, client=AsyncMock())
    store.status = "running"
    event = {
        "kind": "parity",
        "title": "Will Alpha win?",
        "slug": "alpha-win",
        "legs": [
            {
                "token_id": "yes-token",
                "market_id": "condition-1",
                "name": "Yes",
                "outcome": "Yes",
                "title": "Will Alpha win?",
                "event_slug": "alpha-event",
                "fees_enabled": False,
                "fee_rate": None,
            },
            {
                "token_id": "no-token",
                "market_id": "condition-1",
                "name": "No",
                "outcome": "No",
                "title": "Will Alpha win?",
                "event_slug": "alpha-event",
                "fees_enabled": False,
                "fee_rate": None,
            },
        ],
    }
    books = {
        "yes-token": (0.48, 100.0),
        "no-token": (0.48, 100.0),
    }

    with patch("snipe_bot.worker.fetch_best_asks", new=AsyncMock(return_value=books)):
        await worker._execute_arb_packages(AsyncMock(), [event])
        positions = store.open_positions()
        assert len(positions) == 2
        assert positions[0].shares == pytest.approx(positions[1].shares)
        assert {position.category for position in positions} == {"arb_parity"}
        assert store.deployed_usd() == pytest.approx(25.0)
        stats = worker.arbitrage_monitor_stats()
        assert stats["paper_packages"] == 1
        assert stats["paper_legs"] == 2

        await worker._execute_arb_packages(AsyncMock(), [event])
        assert len(store.open_positions()) == 2
        assert worker.arbitrage_monitor_stats()["paper_skips"]["duplicate_package"] == 1

        store.record_redeem(market_id="condition-1", outcome="Yes", payout=1.0, ts=100)
        store.record_redeem(market_id="condition-1", outcome="No", payout=0.0, ts=100)
        assert store.realized_pnl == pytest.approx(25.0 * (1.0 / 0.96 - 1.0))


def test_arbitrage_stats_report_independent_mlb_universe(tmp_path: Path):
    store = PaperStore(tmp_path / "mlb.json", bank_usd=1000.0)
    worker = Worker(store, Settings(), client=AsyncMock())
    worker._arb_mlb_candidates = [
        MarketCandidate(
            condition_id="moneyline",
            token_id="team-a",
            outcome="Team A",
            title="Team A vs. Team B",
            slug="mlb-a-b-2026-08-05",
            event_slug="mlb-a-b-2026-08-05",
            category="sports",
        ),
        MarketCandidate(
            condition_id="moneyline",
            token_id="team-b",
            outcome="Team B",
            title="Team A vs. Team B",
            slug="mlb-a-b-2026-08-05",
            event_slug="mlb-a-b-2026-08-05",
            category="sports",
        ),
    ]

    mlb = worker.arbitrage_monitor_stats()["mlb_daily"]
    assert mlb["enabled"] is True
    assert mlb["events"] == 1
    assert mlb["binary_markets"] == 1
    assert mlb["candidate_legs"] == 2


@pytest.mark.asyncio
async def test_underround_scan_excludes_manual_soccer_candidates(tmp_path: Path):
    store = PaperStore(tmp_path / "mlb-only.json", bank_usd=1000.0)
    worker = Worker(store, Settings(), client=AsyncMock())
    worker._market_discovery = Mock(
        _candidates=[
            MarketCandidate(
                condition_id="soccer-total",
                token_id="soccer-over",
                outcome="Over",
                title="Cruzeiro vs. Chapecoense — O/U 2.5",
                slug="soccer-total",
                event_slug="brco-cru-cha-2026-08-05",
                category="sports",
            ),
            MarketCandidate(
                condition_id="soccer-total",
                token_id="soccer-under",
                outcome="Under",
                title="Cruzeiro vs. Chapecoense — O/U 2.5",
                slug="soccer-total",
                event_slug="brco-cru-cha-2026-08-05",
                category="sports",
            ),
        ]
    )
    worker._arb_mlb_candidates = [
        MarketCandidate(
            condition_id="mlb-total",
            token_id="mlb-over",
            outcome="Over",
            title="Blue Jays vs. Astros — O/U 7.5",
            slug="mlb-total",
            event_slug="mlb-tor-hou-2026-08-05",
            category="sports",
        ),
        MarketCandidate(
            condition_id="mlb-total",
            token_id="mlb-under",
            outcome="Under",
            title="Blue Jays vs. Astros — O/U 7.5",
            slug="mlb-total",
            event_slug="mlb-tor-hou-2026-08-05",
            category="sports",
        ),
    ]
    worker._refresh_arb_mlb = AsyncMock()
    worker._arb_monitor.scan = Mock(return_value=[])

    with patch(
        "snipe_bot.worker.fetch_best_asks",
        new=AsyncMock(return_value={"mlb-over": (0.49, 100), "mlb-under": (0.49, 100)}),
    ):
        await worker._run_arb_scan(AsyncMock())

    events = worker._arb_monitor.scan.call_args.args[0]
    assert len(events) == 1
    assert events[0]["kind"] == "parity"
    assert events[0]["slug"] == "mlb-total"
    assert {leg["token_id"] for leg in events[0]["legs"]} == {"mlb-over", "mlb-under"}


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
