from __future__ import annotations

import json

import httpx
import pytest

from snipe_bot.kickoff import KickoffShadowFeed
from snipe_bot.sports import SportsSnapshot


def fixture_payload(home_goals: int, away_goals: int) -> dict:
    return {
        "response": [
            {
                "id": 42,
                "statusShort": "2H",
                "statusLong": "Second Half",
                "elapsed": 70,
                "goalsHome": home_goals,
                "goalsAway": away_goals,
                "homeTeam": {"name": "Arsenal FC", "logo": "https://img/arsenal.png"},
                "awayTeam": {"name": "Girona FC", "logo": "https://img/girona.png"},
            }
        ]
    }


def primary_snapshot(score: str, goal_at: float | None) -> SportsSnapshot:
    return SportsSnapshot(
        slug="arsenal-girona",
        league="soccer",
        home_team="Arsenal FC",
        away_team="Girona FC",
        status="Second Half",
        live=True,
        ended=False,
        score=score,
        period="2H",
        elapsed="70:00",
        updated_at=goal_at or 0.0,
        source="sportradar",
        last_goal_at=goal_at,
    )


def test_shadow_detects_only_watched_score_changes() -> None:
    feed = KickoffShadowFeed(api_key="test", base_url="https://example.test")
    feed.set_watch_targets({"arsenal-girona": "Arsenal FC vs Girona FC"})
    feed.set_active(True)

    feed.merge_payload(fixture_payload(0, 0), received_at=10.0)
    assert feed.health()["matched_events"] == 1
    assert feed.health()["goal_events"] == 0

    feed.merge_payload(fixture_payload(1, 0), received_at=11.0)
    health = feed.health()
    assert health["goal_events"] == 1
    assert health["last_goal_score"] == "1-0"
    assert health["last_goal_team"] == "Arsenal FC"
    assert feed.consume_goal_signal() is True
    assert feed.consume_goal_signal() is False
    assert feed.goal_age_ms() is not None
    snapshots = feed.recent_goal_snapshots()
    assert len(snapshots) == 1
    assert snapshots[0].goal_team == "Arsenal FC"


def test_poll_interval_has_safe_1500ms_floor_and_paid_budget_ceiling() -> None:
    fast = KickoffShadowFeed(
        api_key="test",
        base_url="https://example.test",
        poll_sec=0.1,
        daily_budget=200_000,
    )
    health = fast.health()
    assert health["poll_sec"] == 1.5
    assert health["daily_budget"] == 95_000


def test_shadow_records_provider_race() -> None:
    feed = KickoffShadowFeed(api_key="test", base_url="https://example.test")
    feed.set_watch_targets({"arsenal-girona": "Arsenal FC vs Girona FC"})
    feed.set_active(True)
    current_primary = primary_snapshot("0-0", None)
    feed.set_primary_lookup(lambda _slug, _title: current_primary)

    feed.merge_payload(fixture_payload(0, 0), received_at=10.0)
    feed.merge_payload(fixture_payload(1, 0), received_at=11.0)
    assert feed.health()["pending_races"] == 1

    current_primary = primary_snapshot("1-0", 12.0)
    feed.merge_payload(fixture_payload(1, 0), received_at=12.0)
    health = feed.health()
    assert health["races"] == 1
    assert health["kickoff_wins"] == 1
    assert health["primary_wins"] == 0
    assert health["last_race_delta_ms"] == 1000.0


@pytest.mark.asyncio
async def test_daily_budget_is_persisted_across_restarts(tmp_path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["x-api-key"] == "test"
        assert request.url.params["live"] == "all"
        return httpx.Response(200, json=fixture_payload(0, 0))

    usage_path = tmp_path / "kickoff_usage.json"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        feed = KickoffShadowFeed(
            api_key="test",
            base_url="https://example.test/api/v1",
            daily_budget=1,
            usage_path=usage_path,
            client=client,
        )
        feed.set_watch_targets({"arsenal-girona": "Arsenal FC vs Girona FC"})
        feed.set_active(True)
        assert await feed.poll_once() is True
        assert await feed.poll_once() is False

    assert calls == 1
    assert json.loads(usage_path.read_text(encoding="utf-8"))["requests"] == 1
    restarted = KickoffShadowFeed(
        api_key="test",
        base_url="https://example.test/api/v1",
        daily_budget=1,
        usage_path=usage_path,
    )
    assert restarted.health()["budget_exhausted"] is True
    assert restarted.health()["requests_today"] == 1
