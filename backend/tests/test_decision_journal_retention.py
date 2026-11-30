"""The local audit journal must not grow forever (2026-11-23: ~65 MB/day),
but calibration needs weeks of history, so old samples are thinned, not wiped
(a first version wiped every rejected row older than 72 h)."""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

from weather_trader.analysis.decision_journal import PaperDecisionJournal

NOW = datetime(2026, 11, 23, 23, tzinfo=UTC)


def _signal(token: str, at: datetime, allowed: bool, probability: str) -> dict[str, object]:
    return {
        "payload": {
            "token_id": token,
            "generated_at": at.isoformat(),
            "allowed": allowed,
            "model_probability": probability,
            "title": "x" * 1000,
        }
    }


def _tokens_by_hour(path) -> set[tuple[str, int]]:
    with sqlite3.connect(path) as connection:
        return {
            (token, int(hour[11:13]))
            for token, hour in connection.execute("SELECT token, hour FROM decisions")
        }


def test_old_rejected_samples_are_thinned_and_the_file_shrinks(tmp_path) -> None:
    path = tmp_path / "paper-audit.sqlite3"
    journal = PaperDecisionJournal(path, rejected_retention=timedelta(hours=72))
    day = datetime(2026, 11, 18, tzinfo=UTC)  # five days old
    signals = []
    for hour in range(24):
        at = day + timedelta(hours=hour)
        signals.append(_signal("favoured", at, allowed=False, probability="0.9"))
        signals.append(_signal("unlikely", at, allowed=False, probability="0.1"))
        for index in range(40):
            signals.append(_signal(f"bulk-{index}", at, allowed=False, probability="0.2"))
    signals.append(_signal("authorized", day, allowed=True, probability="0.3"))
    signals.append(_signal("recent", NOW - timedelta(hours=1), allowed=False, probability="0.1"))
    closed = [{"payload": {"trade_id": "t1", "pnl": "1"}}]
    # append() prunes on the real clock; pinning the last pass to "now" keeps
    # this write from pruning on any date (it used to break once the fixed
    # NOW was more than 72 h in the past), then the controlled pass runs.
    journal._last_pruned_at = datetime.now(UTC)
    asyncio.run(journal.append(signals, closed, "rev"))
    journal._last_pruned_at = None
    size_before = path.stat().st_size

    journal.prune(NOW + timedelta(hours=7))

    kept = _tokens_by_hour(path)
    # Favoured side: every sixth UTC hour plus the token's latest hour (23).
    assert {hour for token, hour in kept if token == "favoured"} == {0, 6, 12, 18, 23}
    # The unlikely side and the bulk of unlikely tokens are dropped.
    assert not any(token == "unlikely" or token.startswith("bulk") for token, _ in kept)
    assert ("authorized", 0) in kept
    assert ("recent", 22) in kept
    assert path.stat().st_size < size_before / 4
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM closures").fetchone()[0] == 1


def test_rejected_samples_past_the_max_age_are_removed(tmp_path) -> None:
    path = tmp_path / "paper-audit.sqlite3"
    journal = PaperDecisionJournal(path, rejected_max_age=timedelta(days=60))
    journal._last_pruned_at = NOW
    ancient = NOW - timedelta(days=61)
    asyncio.run(
        journal.append(
            [
                _signal("ancient", ancient, allowed=False, probability="0.9"),
                _signal("ancient-win", ancient, allowed=True, probability="0.9"),
            ],
            [],
            "rev",
        )
    )

    journal.prune(NOW + timedelta(hours=7))

    assert {token for token, _ in _tokens_by_hour(path)} == {"ancient-win"}


def test_pruning_runs_at_most_once_per_interval(tmp_path) -> None:
    path = tmp_path / "paper-audit.sqlite3"
    journal = PaperDecisionJournal(path, prune_interval=timedelta(hours=6))
    old = datetime.now(UTC) - timedelta(days=5)
    asyncio.run(journal.append([_signal("a", old, False, "0.1")], [], "rev"))
    assert journal.pruned_rows == 1  # first append prunes immediately
    asyncio.run(journal.append([_signal("b", old, False, "0.1")], [], "rev"))
    assert journal.pruned_rows == 1  # within the interval: no second pass
