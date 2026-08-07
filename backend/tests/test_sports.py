from __future__ import annotations

import asyncio
import time

import pytest

from snipe_bot.sports import (
    _best_score_snapshot,
    SportsFeed,
    SportradarFeed,
    SportsSnapshot,
    _coalesce_match_clock,
    _description_means_finished,
    _normalize_espn_event,
    _sofascore_elapsed,
    is_live_and_late,
    is_snapshot_live,
    is_soccer_snapshot,
    snapshot_means_finished,
    watchlist_match_finished,
)


def _snapshot(**overrides: object) -> SportsSnapshot:
    values: dict[str, object] = {
        "slug": "mci-liv-2026-08-01",
        "league": "soccer",
        "home_team": "Manchester City",
        "away_team": "Liverpool",
        "status": "InProgress",
        "live": True,
        "ended": False,
        "score": "2-1",
        "period": "2H",
        "elapsed": "82:10",
        "updated_at": time.monotonic(),
    }
    values.update(overrides)
    return SportsSnapshot(**values)


def test_flashscore_womens_and_transliteration_match_polymarket_title():
    from snipe_bot.sports import _teams_match_title

    title = "UMF Breiðablik vs. Aqtöbe FK — Will UMF Breiðablik vs. Aqtöbe FK end in a draw?"
    assert _teams_match_title("Breidablik W", "Aktobe W", title)
    assert _teams_match_title("Bournemouth (Eng)", "Genoa (Ita)", "AFC Bournemouth vs. Genoa CFC")
    assert not _teams_match_title("Breidablik W", "Aktobe W", "AFC Bournemouth vs. Genoa CFC")


def test_live_soccer_near_end_is_eligible():
    assert is_live_and_late(_snapshot()) is True


def test_schedule_without_clock_keeps_previous_elapsed():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed._snapshots["sr:sport_event:clock"] = _snapshot(
        home_team="FC Utrecht",
        away_team="Sevilla FC",
        period="2H",
        elapsed="49:00",
        provider_event_id="sr:sport_event:clock",
    )
    feed._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": "sr:sport_event:clock",
                        "competitors": [
                            {"name": "FC Utrecht", "qualifier": "home"},
                            {"name": "Sevilla FC", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "2nd_half",
                        "home_score": 0,
                        "away_score": 1,
                    },
                }
            ]
        }
    )
    snapshot = feed._snapshots["sr:sport_event:clock"]
    assert snapshot.period == "2H"
    assert snapshot.elapsed == "49:00"


def test_coalesce_match_clock_keeps_previous_elapsed():
    previous = _snapshot(period="2H", elapsed="49:00")
    period, elapsed = _coalesce_match_clock("2H", None, previous)
    assert period == "2H"
    assert elapsed == "49:00"


def test_halftime_clock_is_pinned_stable():
    from snipe_bot.sports import _canonicalize_match_clock

    assert _canonicalize_match_clock("HT", None) == ("HT", "45:00")
    assert _canonicalize_match_clock("HT", "43:00") == ("HT", "45:00")
    assert _canonicalize_match_clock("Half Time", "41:00") == ("HT", "45:00")

    now = time.monotonic()
    flashscore = _snapshot(
        source="flashscore",
        score="0-0",
        period="HT",
        elapsed=None,
        updated_at=now,
        provider_event_id="fs:ht",
    )
    espn = _snapshot(
        source="espn",
        score="0-0",
        period="HT",
        elapsed="43:00",
        updated_at=now - 0.3,
        provider_event_id="espn:ht",
    )
    selected = _best_score_snapshot([flashscore, espn], now=now)
    assert selected is not None
    assert selected.period == "HT"
    assert selected.elapsed == "45:00"


def test_flashscore_match_url_and_borrowed_mid():
    from snipe_bot.sports import flashscore_event_id, flashscore_match_url

    assert flashscore_event_id("fs:4OWRJCne") == "4OWRJCne"
    assert flashscore_match_url("fs:4OWRJCne") == "https://www.flashscore.com/match/4OWRJCne/"
    assert flashscore_match_url("espn:123") is None

    now = time.monotonic()
    espn = _snapshot(
        source="espn",
        score="1-0",
        period="2H",
        elapsed="67:00",
        updated_at=now,
        provider_event_id="espn:abc",
    )
    flashscore = _snapshot(
        source="flashscore",
        score="1-0",
        period="2H",
        elapsed=None,
        updated_at=now - 0.2,
        provider_event_id="fs:4OWRJCne",
    )
    selected = _best_score_snapshot([espn, flashscore], now=now)
    assert selected is not None
    assert flashscore_event_id(selected.provider_event_id) == "4OWRJCne"


def test_prefer_team_name_keeps_longer_alias():
    from snipe_bot.sports import _prefer_team_name, _teams_from_fixture_title

    assert _prefer_team_name("Bucaramanga", "Atlético Bucaramanga") == "Atlético Bucaramanga"
    assert _prefer_team_name("Atlético Bucaramanga", "Bucaramanga") == "Atlético Bucaramanga"
    assert _teams_from_fixture_title(
        "Atlético Bucaramanga vs. Cúcuta Deportivo: O/U 0.5"
    ) == ("Atlético Bucaramanga", "Cúcuta Deportivo")


def test_best_score_borrows_espn_clock_when_flashscore_omits_elapsed():
    now = time.monotonic()
    flashscore = _snapshot(
        source="flashscore",
        score="1-1",
        period="2H",
        elapsed=None,
        updated_at=now,
        provider_event_id="fs:1",
        home_team="Bucaramanga",
        away_team="Cucuta",
        home_logo=None,
    )
    espn = _snapshot(
        source="espn",
        score="1-1",
        period="2H",
        elapsed="88:00",
        updated_at=now - 0.4,
        provider_event_id="espn:1",
        home_team="Atlético Bucaramanga",
        away_team="Cúcuta Deportivo",
        home_logo="https://example.test/home.png",
        away_logo="https://example.test/away.png",
    )
    selected = _best_score_snapshot([flashscore, espn], now=now)
    assert selected is not None
    assert selected.source == "flashscore"
    assert selected.score == "1-1"
    assert selected.period == "2H"
    assert selected.elapsed == "88:00"
    assert selected.home_team == "Atlético Bucaramanga"
    assert selected.away_team == "Cúcuta Deportivo"
    assert selected.home_logo == "https://example.test/home.png"
    assert selected.away_logo == "https://example.test/away.png"


def test_coalesce_does_not_borrow_earlier_half_minute():
    previous = _snapshot(period="1H", elapsed="44:00")
    period, elapsed = _coalesce_match_clock("2H", None, previous)
    assert period == "2H"
    assert elapsed is None


def test_sofascore_elapsed_uses_played_seconds():
    assert _sofascore_elapsed({"time": {"played": 2460}}, "1H") == "41:00"
    assert _sofascore_elapsed({"time": {"played": 240}}, "2H") == "49:00"


def test_gamma_liga_mx_code_and_plain_minute_are_soccer_late():
    snapshot = _snapshot(league="mex", period="2H", elapsed="81")

    assert is_soccer_snapshot(snapshot) is True
    assert is_live_and_late(snapshot) is True


def test_unknown_soccer_league_is_recognized_by_half_labels():
    snapshot = _snapshot(league="future_league_code", period="2H", elapsed="81")

    assert is_soccer_snapshot(snapshot) is True


def test_score_checkpoint_recovers_goal_across_restart(tmp_path):
    checkpoint = tmp_path / "sports_scores.json"
    target = {"mls-por-sea-2026-08-01": "Portland Timbers vs. Seattle Sounders FC"}

    first = SportsFeed(manual_only=True, score_checkpoint_path=checkpoint)
    first.set_watch_targets(target)
    first.seed_snapshot(
        _snapshot(
            slug="mls-por-sea-2026-08-01",
            league="mls",
            home_team="Portland Timbers",
            away_team="Seattle Sounders FC",
            score="1-1",
            elapsed="88",
        )
    )

    restarted = SportsFeed(manual_only=True, score_checkpoint_path=checkpoint)
    restarted.set_watch_targets(target)
    restarted.seed_snapshot(
        _snapshot(
            slug="mls-por-sea-2026-08-01",
            league="mls",
            home_team="Portland Timbers",
            away_team="Seattle Sounders FC",
            score="2-1",
            elapsed="90",
        )
    )
    recovered = restarted.snapshot_for(
        "mls-por-sea-2026-08-01",
        "Portland Timbers vs. Seattle Sounders FC",
    )

    assert recovered is not None
    assert recovered.goal_team == "Portland Timbers"
    assert recovered.last_goal_at is not None
    assert restarted.consume_goal_signal() is True

    restarted_again = SportsFeed(manual_only=True, score_checkpoint_path=checkpoint)
    restarted_again.set_watch_targets(target)
    restarted_again.seed_snapshot(
        _snapshot(
            slug="mls-por-sea-2026-08-01",
            league="mls",
            home_team="Portland Timbers",
            away_team="Seattle Sounders FC",
            score="2-1",
            elapsed="90",
        )
    )
    still_recent = restarted_again.snapshot_for(
        "mls-por-sea-2026-08-01",
        "Portland Timbers vs. Seattle Sounders FC",
    )

    assert still_recent is not None
    assert still_recent.goal_team == "Portland Timbers"
    assert still_recent.last_goal_at is not None
    assert restarted_again.consume_goal_signal() is True


def test_scheduled_or_early_game_is_rejected():
    assert is_live_and_late(_snapshot(live=False)) is False
    assert is_live_and_late(_snapshot(period="1H", elapsed="44:00")) is False


def test_stale_feed_snapshot_is_rejected():
    assert is_live_and_late(_snapshot(updated_at=time.monotonic() - 31)) is False


def test_quiet_sportradar_push_snapshot_stays_live_during_match():
    assert is_snapshot_live(
        _snapshot(source="sportradar", updated_at=time.monotonic() - 10 * 60)
    ) is True


def test_recent_push_goal_beats_newer_polling_snapshot():
    now = time.monotonic()
    push_goal = _snapshot(
        source="sportradar",
        score="1-1",
        goal_team="Liverpool",
        last_goal_at=now - 0.05,
        updated_at=now - 0.05,
    )
    polling = _snapshot(
        source="espn",
        score="1-0",
        goal_team=None,
        last_goal_at=None,
        updated_at=now,
    )

    assert _best_score_snapshot([push_goal, polling], now=now) is push_goal


def test_higher_scoreline_beats_stale_recent_goal_snapshot():
    now = time.monotonic()
    stale_goal = _snapshot(
        source="sportradar",
        score="0-1",
        period="HT",
        goal_team="Boca Juniors",
        last_goal_at=now - 0.05,
        updated_at=now - 0.05,
    )
    fresher_score = _snapshot(
        source="espn",
        score="1-1",
        period="2H",
        elapsed="57:00",
        goal_team=None,
        last_goal_at=None,
        updated_at=now,
        home_team="River Plate",
        away_team="Boca Juniors",
    )

    selected = _best_score_snapshot([stale_goal, fresher_score], now=now)
    assert selected.score == "1-1"
    assert selected.source == "espn"
    # Inherit/synthesize a wake so the higher scoreline does not drop the lane.
    assert selected.last_goal_at == pytest.approx(now)
    assert selected.goal_team == "River Plate"


def test_score_change_goal_wakes_on_dual_side_jump():
    from snipe_bot.sports import _score_change_goal

    assert _score_change_goal("1-0", "2-1") == "home"
    assert _score_change_goal("1-0", "1-2") == "away"
    assert _score_change_goal("0-0", "2-0") == "home"
    assert _score_change_goal("1-1", "1-1") is None
    assert _score_change_goal("2-1", "1-1") is None


def test_external_score_delta_wakes_goal_lane(tmp_path):
    feed = SportsFeed(score_checkpoint_path=tmp_path / "scores.json")
    external = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed.attach_external(external)
    base = {
        "schedules": [
            {
                "sport_event": {
                    "id": "sr:sport_event:delta",
                    "competitors": [
                        {"name": "Burnley FC", "qualifier": "home"},
                        {"name": "Torino FC", "qualifier": "away"},
                    ],
                },
                "sport_event_status": {
                    "status": "live",
                    "match_status": "1st_half",
                    "home_score": 0,
                    "away_score": 0,
                },
            }
        ]
    }
    external._merge_schedule(base)
    assert feed.snapshot_for("burnley-torino", "Burnley FC vs Torino FC").score == "0-0"

    changed = {
        "schedules": [
            {
                **base["schedules"][0],
                "sport_event_status": {
                    **base["schedules"][0]["sport_event_status"],
                    "away_score": 1,
                },
            }
        ]
    }
    external._merge_schedule(changed)
    snapshot = feed.snapshot_for("burnley-torino", "Burnley FC vs Torino FC")

    assert snapshot is not None
    assert snapshot.goal_team == "Torino FC"
    assert snapshot.last_goal_at is not None
    assert feed.consume_goal_signal() is True


def test_external_snapshot_keeps_polymarket_team_logos_and_normalizes_period():
    feed = SportsFeed()
    external = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed.attach_external(external)
    feed.seed_snapshot(
        _snapshot(
            home_logo="https://polymarket.test/home.png",
            away_logo="https://polymarket.test/away.png",
        )
    )
    external._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": "sr:sport_event:logos",
                        "competitors": [
                            {"name": "Manchester City", "qualifier": "home"},
                            {"name": "Liverpool", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "in_progress",
                        "match_clock": "28:00",
                        "home_score": 1,
                        "away_score": 0,
                    },
                }
            ]
        }
    )

    snapshot = feed.snapshot_for(
        "mci-liv-2026-08-01",
        "Manchester City vs Liverpool",
    )

    assert snapshot is not None
    assert snapshot.home_logo == "https://polymarket.test/home.png"
    assert snapshot.away_logo == "https://polymarket.test/away.png"
    assert snapshot.period == "1H"


def test_only_fresh_in_progress_snapshot_is_live():
    assert is_snapshot_live(_snapshot(period="1H", elapsed="10:00")) is True
    assert is_snapshot_live(_snapshot(status="1H", period="1H", elapsed="45")) is True
    assert is_snapshot_live(_snapshot(status="", period="2H", elapsed="46")) is True
    assert is_snapshot_live(_snapshot(status="HT", period="HT", elapsed="")) is True
    assert is_snapshot_live(_snapshot(live=False, status="scheduled")) is False
    assert is_snapshot_live(_snapshot(ended=True, status="ended")) is False
    assert is_snapshot_live(_snapshot(live=True, ended=False, status="Full-Time", period="FT")) is False


def test_full_time_description_means_finished():
    assert _description_means_finished("Full-Time") is True
    assert _description_means_finished("final", "2H") is True
    assert _description_means_finished("In Progress", "2H") is False
    assert snapshot_means_finished(_snapshot(ended=False, period="FT", status="ended")) is True
    assert watchlist_match_finished({"ended": False, "period": "FT"}) is True


def test_watchlist_match_finished_after_kickoff_grace_when_not_live():
    from datetime import UTC, datetime

    now = datetime(2026, 8, 3, 20, 0, tzinfo=UTC)
    stale = {
        "ended": False,
        "live": False,
        "period": None,
        "start_time": "2026-08-03T17:00:00+00:00",
    }
    assert watchlist_match_finished(stale, now=now) is True
    assert watchlist_match_finished({**stale, "live": True}, now=now) is False
    assert watchlist_match_finished(
        {**stale, "start_time": "2026-08-03T18:00:00+00:00"},
        now=now,
    ) is False


def test_best_score_prefers_finished_over_stale_live():
    now = time.monotonic()
    live_stale = _snapshot(live=True, ended=False, score="0-1", period="2H", updated_at=now)
    finished = _snapshot(
        live=False,
        ended=True,
        status="Full-Time",
        score="1-1",
        period="FT",
        updated_at=now - 1.0,
    )
    selected = _best_score_snapshot([live_stale, finished], now=now)
    assert selected is not None
    assert selected.ended is True
    assert selected.score == "1-1"


def test_espn_full_time_normalizes_to_finished():
    event = {
        "id": "1",
        "competitions": [
            {
                "status": {
                    "type": {
                        "state": "post",
                        "completed": False,
                        "description": "Full-Time",
                    }
                },
                "competitors": [
                    {"homeAway": "home", "score": "2", "team": {"displayName": "A"}},
                    {"homeAway": "away", "score": "1", "team": {"displayName": "B"}},
                ],
            }
        ],
    }
    normalized = _normalize_espn_event(event)
    assert normalized["status"]["type"] == "finished"


def test_same_score_packet_preserves_recent_goal_context():
    feed = SportsFeed(manual_only=True)
    feed.set_watch_targets({"mci-liv-2026-08-01": "Manchester City vs Liverpool"})
    baseline = _snapshot(score="1-1", updated_at=time.monotonic() - 1.0)
    goal = _snapshot(score="2-1", updated_at=time.monotonic() - 0.2)
    clock_tick = _snapshot(score="2-1", elapsed="83:00", updated_at=time.monotonic())

    feed._remember_snapshot(baseline)
    feed._remember_snapshot(goal)
    feed._remember_snapshot(clock_tick)

    latest = feed.snapshot_for("mci-liv-2026-08-01", "Manchester City vs Liverpool")
    assert latest is not None
    assert latest.goal_team == "Manchester City"
    assert latest.last_goal_at == goal.updated_at
    assert feed.consume_goal_signal() is True


def test_gamma_seed_uses_first_score_as_baseline_then_detects_change():
    feed = SportsFeed(manual_only=True)
    feed.set_watch_targets({"mci-liv-2026-08-01": "Manchester City vs Liverpool"})
    first = _snapshot(score="1-1", source="gamma", updated_at=time.monotonic() - 6.0)
    changed = _snapshot(score="1-2", source="gamma", updated_at=time.monotonic())

    feed.seed_snapshot(first)
    assert feed.consume_goal_signal() is False
    feed.seed_snapshot(changed)

    latest = feed.snapshot_for("mci-liv-2026-08-01", "Manchester City vs Liverpool")
    assert latest is not None
    assert latest.goal_team == "Liverpool"
    assert latest.last_goal_at == changed.updated_at
    assert feed.consume_goal_signal() is True


def test_sportradar_goal_event_matches_polymarket_title():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": "sr:sport_event:1",
                        "competitors": [
                            {"name": "Manchester City", "qualifier": "home"},
                            {"name": "Liverpool", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "2nd_half",
                        "home_score": 1,
                        "away_score": 0,
                    },
                }
            ]
        }
    )
    feed._process_push_payload(
        {
            "metadata": {"sport_event_id": "sr:sport_event:1"},
            "payload": {
                "sport_event_status": {
                    "status": "live",
                    "match_status": "2nd_half",
                    "home_score": 2,
                    "away_score": 0,
                },
                "event": {
                    "type": "score_change",
                    "match_clock": "82:10",
                    "players": [{"type": "scorer", "name": "Erling Haaland"}],
                },
            },
        }
    )

    snapshot = feed.snapshot_for(
        "",
        "Will Manchester City beat Liverpool?",
    )
    assert snapshot is not None
    assert snapshot.score == "2-0"
    assert snapshot.goal_scorer == "Erling Haaland"
    assert snapshot.source == "sportradar"
    assert is_live_and_late(snapshot, goal_window_seconds=20.0) is True
    assert feed.health()["push_goal_events"] == 1
    assert feed.health()["flashscore_goal_events"] == 0


def test_public_score_fallback_maps_manual_fixture_and_detects_goal():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
        score_fallback_enabled=True,
    )
    feed.set_watch_targets({"utrecht-sevilla": "FC Utrecht vs Sevilla FC"})
    baseline = {
        "events": [
            {
                "id": 123,
                "slug": "fc-utrecht-sevilla",
                "status": {"type": "inprogress", "description": "1st half"},
                "homeTeam": {"id": 1, "name": "FC Utrecht"},
                "awayTeam": {"id": 2, "name": "Sevilla"},
                "homeScore": {"current": 0},
                "awayScore": {"current": 0},
            }
        ]
    }
    feed._merge_score_fallback(baseline)
    assert feed.snapshot_for("utrecht-sevilla", "FC Utrecht vs Sevilla FC").score == "0-0"
    changed = {
        **baseline,
        "events": [{
            **baseline["events"][0],
            "awayScore": {"current": 1},
        }],
    }
    feed._merge_score_fallback(changed)
    snapshot = feed.snapshot_for("utrecht-sevilla", "FC Utrecht vs Sevilla FC")
    assert snapshot is not None
    assert snapshot.source == "espn"
    assert snapshot.score == "0-1"
    assert snapshot.goal_team == "Sevilla"
    assert feed.consume_goal_signal() is True


def test_flashscore_board_maps_manual_fixture_and_detects_goal():
    from snipe_bot.sports import parse_flashscore_board

    div = "\u00f7"
    sep = "\u00ac"

    def record(*, event_id: str, home: str, away: str, home_score: str, away_score: str, stage: str = "13") -> str:
        fields = {
            "AA": event_id,
            "AB": "2",
            "AC": stage,
            "AE": home,
            "AF": away,
            "AG": home_score,
            "AH": away_score,
            "AI": "y",
            "AN": "y",
        }
        return sep.join(f"{key}{div}{value}" for key, value in fields.items())

    parsed = parse_flashscore_board(record(event_id="4OWRJCne", home="LDU Quito", away="Delfin", home_score="0", away_score="0") + "~")
    assert parsed[0]["score"] == "0-0"
    assert parsed[0]["live"] is True
    assert parsed[0]["period"] == "2H"

    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
        flashscore_enabled=True,
    )
    feed.set_watch_targets({"ldu-delfin": "LDU Quito vs. Delfin SC"})
    feed._merge_flashscore_board(
        record(event_id="4OWRJCne", home="LDU Quito", away="Delfin", home_score="0", away_score="0") + "~"
    )
    assert feed.snapshot_for("ldu-delfin", "LDU Quito vs. Delfin SC").score == "0-0"
    feed._merge_flashscore_board(
        record(event_id="4OWRJCne", home="LDU Quito", away="Delfin", home_score="1", away_score="0") + "~"
    )
    snapshot = feed.snapshot_for("ldu-delfin", "LDU Quito vs. Delfin SC")
    assert snapshot is not None
    assert snapshot.source == "flashscore"
    assert snapshot.score == "1-0"
    assert snapshot.goal_team == "LDU Quito"
    assert feed.consume_goal_signal() is True
    assert feed.health()["flashscore_goal_events"] == 1


def test_flashscore_keeps_exact_watch_slug_when_display_title_temporarily_degrades():
    div = "\u00f7"
    sep = "\u00ac"
    board = sep.join(
        [
            f"AA{div}SYLyrJJa",
            f"AB{div}2",
            f"AC{div}13",
            f"AE{div}Millonarios",
            f"AF{div}Dep. Pasto",
            f"AG{div}2",
            f"AH{div}0",
            f"AI{div}y",
            f"AN{div}y",
        ]
    ) + "~"
    slug = "col1-mif-adp-2026-08-04"
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
        flashscore_enabled=True,
        manual_only=True,
    )
    feed.set_watch_targets(
        {slug: "Millonarios FC vs. AD Pasto — Will the match end in a draw?"}
    )
    feed._merge_flashscore_board(board)

    # Discovery can briefly expose only compact slug aliases while Gamma is
    # refreshing. The provider mapping already proved the fixture identity,
    # so the exact watch slug must continue returning the live score.
    snapshot = feed.snapshot_for(slug, "MIF vs ADP", register=False)
    assert snapshot is not None
    assert snapshot.live is True
    assert snapshot.score == "2-0"
    assert snapshot.source == "flashscore"


def test_flashscore_direct_incidents_bypass_stale_board_and_handle_var():
    from snipe_bot.sports import parse_flashscore_incident_score

    div = "\u00f7"
    sep = "\u00ac"
    board = sep.join(
        [
            f"AA{div}4OWRJCne",
            f"AB{div}2",
            f"AC{div}1",
            f"AE{div}LDU Quito",
            f"AF{div}Delfin",
            f"AG{div}0",
            f"AH{div}0",
            f"AI{div}y",
        ]
    ) + "~"
    goal_incidents = sep.join(
        [
            f"AC{div}1st Half",
            f"IG{div}1",
            f"IH{div}0",
            f"IB{div}12'",
        ]
    ) + "~"
    var_incidents = sep.join(
        [
            f"AC{div}1st Half",
            f"IG{div}0",
            f"IH{div}0",
            f"IB{div}13'",
        ]
    ) + "~"

    assert parse_flashscore_incident_score(goal_incidents)["score"] == "1-0"
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
        flashscore_enabled=True,
    )
    feed.set_watch_targets({"ldu-delfin": "LDU Quito vs. Delfin SC"})
    feed._merge_flashscore_board(board)
    feed._merge_flashscore_incidents("4OWRJCne", goal_incidents)
    assert feed.snapshot_for("ldu-delfin", "LDU Quito vs Delfin SC").score == "1-0"
    assert feed.consume_goal_signal() is True

    # The cached aggregate board must not revert the direct score.
    feed._merge_flashscore_board(board)
    assert feed.snapshot_for("ldu-delfin", "LDU Quito vs Delfin SC").score == "1-0"

    # A correction on the direct incident feed remains authoritative.
    feed._merge_flashscore_incidents("4OWRJCne", var_incidents)
    corrected = feed.snapshot_for("ldu-delfin", "LDU Quito vs Delfin SC")
    assert corrected.score == "0-0"

    # If a legitimate goal follows the annulled one, its baseline must be the
    # corrected score rather than the discarded 1-0 transition.
    feed._merge_flashscore_incidents("4OWRJCne", goal_incidents)
    replacement_goal = feed.snapshot_for("ldu-delfin", "LDU Quito vs Delfin SC")
    assert replacement_goal.score == "1-0"
    assert replacement_goal.previous_score == "0-0"
    assert replacement_goal.goal_team == "LDU Quito"


def test_goal_before_schedule_is_backfilled_with_team_names():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed._process_push_payload(
        {
            "metadata": {"sport_event_id": "sr:sport_event:early"},
            "payload": {
                "sport_event_status": {
                    "status": "live",
                    "match_status": "2nd_half",
                    "home_score": 0,
                    "away_score": 1,
                },
                "event": {"type": "score_change", "competitor": "away"},
            },
        }
    )
    feed._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": "sr:sport_event:early",
                        "competitors": [
                            {"name": "Arsenal FC", "qualifier": "home"},
                            {"name": "Girona FC", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "2nd_half",
                        "home_score": 0,
                        "away_score": 1,
                    },
                }
            ]
        }
    )
    snapshot = feed.snapshot_for("", "Arsenal FC vs Girona FC")
    assert snapshot is not None
    assert snapshot.goal_team == "Girona FC"
    assert feed.health()["last_goal_away"] == "Girona FC"


def test_manual_goal_before_schedule_mapping_is_buffered_and_replayed():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
        manual_only=True,
    )
    feed.set_watch_targets({"union-cagliari": "Union Berlin vs Cagliari Calcio"})
    feed._process_push_payload(
        {
            "metadata": {"sport_event_id": "sr:sport_event:union"},
            "payload": {
                "sport_event_status": {
                    "status": "live",
                    "match_status": "2nd_half",
                    "home_score": 1,
                    "away_score": 2,
                },
                "event": {
                    "type": "score_change",
                    "competitor": "home",
                    "match_clock": "78:10",
                },
            },
        }
    )

    assert feed.consume_goal_signal() is False
    assert feed.health()["pending_goal_events"] == 1

    feed._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": "sr:sport_event:union",
                        "competitors": [
                            {"name": "Union Berlin", "qualifier": "home"},
                            {"name": "Cagliari Calcio", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "2nd_half",
                        "home_score": 1,
                        "away_score": 2,
                    },
                }
            ]
        }
    )

    snapshot = feed.snapshot_for("union-cagliari", "Union Berlin vs Cagliari Calcio")
    assert snapshot is not None
    assert snapshot.score == "1-2"
    assert snapshot.goal_team == "Union Berlin"
    assert snapshot.last_goal_at is not None
    assert feed.consume_goal_signal() is True
    assert feed.health()["replayed_goal_events"] == 1
    assert feed.health()["pending_goal_events"] == 0


def _goal_payload() -> dict[str, object]:
    return {
        "metadata": {"sport_event_id": "sr:sport_event:wakeup"},
        "payload": {
            "sport_event_status": {
                "status": "live",
                "match_status": "2nd_half",
                "home_score": 1,
                "away_score": 0,
            },
            "event": {"type": "score_change", "competitor": "home"},
        },
    }


def test_goal_sets_fast_lane_signal():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed._process_push_payload(_goal_payload())

    assert asyncio.run(feed.wait_for_goal(0.01)) is True
    assert asyncio.run(feed.wait_for_goal(0.001)) is False


def test_sportradar_reuses_event_match_cache():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": "sr:sport_event:cached",
                        "competitors": [
                            {"name": "Arsenal FC", "qualifier": "home"},
                            {"name": "Girona FC", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {"status": "live", "match_status": "1st_half"},
                }
            ]
        }
    )

    first = feed.snapshot_for("arsenal-girona", "Arsenal FC vs Girona FC")
    second = feed.snapshot_for("arsenal-girona", "Arsenal FC vs Girona FC")

    assert first is second
    assert feed._event_match_cache["arsenal-girona"] == "sr:sport_event:cached"


def test_schedule_score_change_is_treated_as_goal_fallback():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    base = {
        "schedules": [
            {
                "sport_event": {
                    "id": "sr:sport_event:score",
                    "competitors": [
                        {"name": "Queretaro FC", "qualifier": "home"},
                        {"name": "Tigres UANL", "qualifier": "away"},
                    ],
                },
                "sport_event_status": {
                    "status": "live",
                    "match_status": "2nd_half",
                    "home_score": 1,
                    "away_score": 1,
                },
            }
        ]
    }
    feed._merge_schedule(base)
    updated = {
        **base,
        "schedules": [
            {
                **base["schedules"][0],
                "sport_event_status": {
                    **base["schedules"][0]["sport_event_status"],
                    "home_score": 2,
                },
            }
        ],
    }
    feed._merge_schedule(updated)

    snapshot = feed.snapshot_for("", "Queretaro FC vs Tigres UANL")
    assert snapshot is not None
    assert snapshot.last_goal_at is not None
    assert snapshot.goal_team == "Queretaro FC"
    assert feed.health()["goal_events"] == 1
    assert feed.health()["schedule_goal_events"] == 1
    assert feed.health()["push_goal_events"] == 0


def test_polymarket_score_change_is_treated_as_goal_fallback():
    feed = SportsFeed()
    now = time.monotonic()
    feed._remember_snapshot(_snapshot(slug="mex-que-tig", score="1-1", updated_at=now))
    feed._remember_snapshot(_snapshot(slug="mex-que-tig", score="2-1", updated_at=now + 0.01))

    snapshot = feed.snapshot_for("mex-que-tig", "Manchester City vs Liverpool")
    assert snapshot is not None
    assert snapshot.last_goal_at == pytest.approx(now + 0.01)
    assert snapshot.goal_team == "Manchester City"
    assert asyncio.run(feed.wait_for_goal(0.01)) is True
    assert feed.health()["polymarket_goal_events"] == 1
    assert feed.health()["gamma_goal_events"] == 0


def test_gamma_score_change_counts_separately_from_polymarket_ws():
    feed = SportsFeed()
    now = time.monotonic()
    feed._remember_snapshot(_snapshot(slug="mex-que-tig", score="0-0", updated_at=now, source="gamma"))
    feed._remember_snapshot(
        _snapshot(slug="mex-que-tig", score="1-0", updated_at=now + 0.01, source="gamma")
    )
    assert feed.consume_goal_signal() is True
    assert feed.health()["gamma_goal_events"] == 1
    assert feed.health()["polymarket_goal_events"] == 0


def test_unknown_push_goal_requests_immediate_team_mapping():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    feed._process_push_payload(_goal_payload())

    assert feed._schedule_refresh.is_set()


def test_score_rollback_clears_provisional_goal_trigger():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
    )
    event_id = "sr:sport_event:rollback"
    feed._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": event_id,
                        "competitors": [
                            {"name": "Home FC", "qualifier": "home"},
                            {"name": "Away FC", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "1st_half",
                        "home_score": 0,
                        "away_score": 0,
                    },
                }
            ]
        }
    )

    def update(score: int) -> dict[str, object]:
        return {
            "metadata": {"sport_event_id": event_id},
            "payload": {
                "sport_event_status": {
                    "status": "live",
                    "match_status": "1st_half",
                    "home_score": score,
                    "away_score": 0,
                },
                "event": {"type": "score_change", "competitor": "home"},
            },
        }

    feed._process_push_payload(update(1))
    assert feed.consume_goal_signal() is True
    feed._process_push_payload(update(0))

    snapshot = feed.snapshot_for("", "Home FC vs Away FC")
    assert snapshot is not None
    assert snapshot.last_goal_at is None
    assert snapshot.goal_team is None
    assert feed.consume_goal_signal() is False


def test_manual_sportradar_ignores_unwatched_goal_events():
    feed = SportradarFeed(
        api_key="test-key",
        push_url="https://example.test/{access_level}/push",
        schedule_url="https://example.test/{access_level}/{language}/schedule",
        manual_only=True,
    )
    feed._merge_schedule(
        {
            "schedules": [
                {
                    "sport_event": {
                        "id": "sr:sport_event:watched",
                        "competitors": [
                            {"name": "Arsenal FC", "qualifier": "home"},
                            {"name": "Girona FC", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "1st_half",
                        "home_score": 0,
                        "away_score": 0,
                    },
                },
                {
                    "sport_event": {
                        "id": "sr:sport_event:global",
                        "competitors": [
                            {"name": "CD Guastatoya", "qualifier": "home"},
                            {"name": "CD Malacateco", "qualifier": "away"},
                        ],
                    },
                    "sport_event_status": {
                        "status": "live",
                        "match_status": "1st_half",
                        "home_score": 0,
                        "away_score": 0,
                    },
                },
            ]
        }
    )
    feed.set_watch_targets({"arsenal-girona": "Arsenal FC vs Girona FC"})

    def goal(event_id: str, home_score: int) -> dict[str, object]:
        return {
            "metadata": {"sport_event_id": event_id},
            "payload": {
                "sport_event_status": {
                    "status": "live",
                    "match_status": "1st_half",
                    "home_score": home_score,
                    "away_score": 0,
                },
                "event": {"type": "score_change", "competitor": "home"},
            },
        }

    feed._process_push_payload(goal("sr:sport_event:global", 1))
    assert feed.consume_goal_signal() is False
    feed._process_push_payload(goal("sr:sport_event:watched", 1))

    assert feed.consume_goal_signal() is True
    assert feed.health()["goal_events"] == 1
    assert feed.health()["ignored_goal_events"] == 1
    assert feed.health()["watched_events"] == 1
    assert feed.health()["last_goal_home"] == "Arsenal FC"


def test_manual_polymarket_feed_ignores_unwatched_scores():
    feed = SportsFeed(manual_only=True)
    feed.set_watch_targets({"arsenal-girona": "Arsenal FC vs Girona FC"})
    now = time.monotonic()

    feed._remember_snapshot(
        _snapshot(
            slug="global-match",
            home_team="CD Guastatoya",
            away_team="CD Malacateco",
            score="0-0",
            updated_at=now,
        )
    )
    feed._remember_snapshot(
        _snapshot(
            slug="global-match",
            home_team="CD Guastatoya",
            away_team="CD Malacateco",
            score="1-0",
            updated_at=now + 0.01,
        )
    )
    assert feed.consume_goal_signal() is False

    feed._remember_snapshot(
        _snapshot(
            slug="arsenal-girona",
            home_team="Arsenal FC",
            away_team="Girona FC",
            score="0-0",
            updated_at=now + 0.02,
        )
    )
    feed._remember_snapshot(
        _snapshot(
            slug="arsenal-girona",
            home_team="Arsenal FC",
            away_team="Girona FC",
            score="1-0",
            updated_at=now + 0.03,
        )
    )

    assert feed.consume_goal_signal() is True
    snapshot = feed.snapshot_for("arsenal-girona", "Arsenal FC vs Girona FC")
    assert snapshot is not None
    assert snapshot.score == "1-0"
