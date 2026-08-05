from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import time
from typing import Any

import httpx

from snipe_bot.sports import SportsSnapshot, _score_change_goal, _score_pair, _teams_match_title


logger = logging.getLogger(__name__)

PrimaryLookup = Callable[[str, str], SportsSnapshot | None]


class KickoffShadowFeed:
    """Quota-safe KickoffAPI evaluator with an opt-in goal signal.

    The free key is REST-only and permits just 100 requests per UTC day. One
    global ``fixtures?live=all`` request covers every watched fixture, so the
    request count is independent of the number of simultaneous games. Usage
    is persisted separately from paper metrics to survive service restarts.
    Worker keeps the signal shadow-only unless ``kickoff_hot_lane_enabled``
    has explicitly been enabled after provider-race validation.
    """

    LIVE_STATES = {"1H", "HT", "2H", "ET", "BT", "P", "INT", "SUSP"}
    ENDED_STATES = {"FT", "AET", "PEN", "PST", "CANC", "ABD", "AWD", "WO"}

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        poll_sec: float = 30.0,
        idle_poll_sec: float = 300.0,
        daily_budget: int = 80,
        usage_path: Path | str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        # KickoffAPI's paid plan supports a much faster global live snapshot.
        # Keep a hard floor so a bad env value cannot create a tight busy loop.
        self.poll_sec = max(1.5, float(poll_sec))
        self.idle_poll_sec = max(self.poll_sec, float(idle_poll_sec))
        # 95,000 leaves headroom below Pro's published 100,000/day allowance.
        # The default remains 80 until the operator upgrades the account.
        self.daily_budget = max(1, min(95_000, int(daily_budget)))
        self.usage_path = Path(usage_path) if usage_path else None
        self._client = client
        self._owns_client = client is None
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._active_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._goal_signal = asyncio.Event()
        self._active = False
        self._watch_targets: dict[str, str] = {}
        self._snapshots: dict[str, SportsSnapshot] = {}
        self._primary_lookup: PrimaryLookup | None = None
        self._usage_day = datetime.now(UTC).date().isoformat()
        self._requests_today = 0
        self._http_status: int | None = None
        self._last_poll_at = 0.0
        self._last_latency_ms: float | None = None
        self._last_error: str | None = None
        self._matched_events = 0
        self._goal_events = 0
        self._last_goal_at = 0.0
        self._last_goal_home: str | None = None
        self._last_goal_away: str | None = None
        self._last_goal_score: str | None = None
        self._last_goal_team: str | None = None
        self._races = 0
        self._kickoff_wins = 0
        self._primary_wins = 0
        self._last_race_winner: str | None = None
        self._last_race_delta_ms: float | None = None
        self._pending_races: dict[str, tuple[str, str, float]] = {}
        self._load_usage()

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def set_primary_lookup(self, lookup: PrimaryLookup | None) -> None:
        self._primary_lookup = lookup

    def set_watch_targets(self, targets: dict[str, str]) -> None:
        next_targets = {
            str(key).casefold(): str(title)
            for key, title in targets.items()
            if key and title
        }
        changed = next_targets != self._watch_targets
        self._watch_targets = next_targets
        if changed:
            self._wake_event.set()
        if not self._watch_targets:
            self._snapshots.clear()
            self._pending_races.clear()
            self._goal_signal.clear()

    def set_active(self, active: bool) -> None:
        next_active = bool(active and self._watch_targets)
        changed = next_active != self._active
        self._active = next_active
        if self._active:
            self._active_event.set()
            if changed:
                self._wake_event.set()
        else:
            self._active_event.clear()
            self._wake_event.set()

    def start(self) -> None:
        if not self.enabled:
            return
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="kickoff-shadow")

    async def stop(self) -> None:
        self._stop.set()
        self._active_event.set()
        self._wake_event.set()
        self._goal_signal.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def health(self) -> dict[str, Any]:
        self._reset_usage_if_needed()
        return {
            "enabled": self.enabled,
            "shadow_only": True,
            "active": self._active,
            "deferred_until_start": self.enabled and not self._active,
            "http_status": self._http_status,
            "poll_sec": self.poll_sec,
            "idle_poll_sec": self.idle_poll_sec,
            "effective_poll_sec": self.poll_sec if self._matched_events else self.idle_poll_sec,
            "daily_budget": self.daily_budget,
            "requests_today": self._requests_today,
            "remaining_budget": max(0, self.daily_budget - self._requests_today),
            "budget_exhausted": self._requests_today >= self.daily_budget,
            "watch_targets": len(self._watch_targets),
            "matched_events": self._matched_events,
            "last_poll_at": self._last_poll_at or None,
            "last_latency_ms": self._last_latency_ms,
            "last_error": self._last_error,
            "goal_events": self._goal_events,
            "last_goal_at": self._last_goal_at or None,
            "last_goal_home": self._last_goal_home,
            "last_goal_away": self._last_goal_away,
            "last_goal_score": self._last_goal_score,
            "last_goal_team": self._last_goal_team,
            "races": self._races,
            "kickoff_wins": self._kickoff_wins,
            "primary_wins": self._primary_wins,
            "pending_races": len(self._pending_races),
            "last_race_winner": self._last_race_winner,
            "last_race_delta_ms": self._last_race_delta_ms,
        }

    def consume_goal_signal(self) -> bool:
        if not self._goal_signal.is_set():
            return False
        self._goal_signal.clear()
        return True

    async def wait_for_goal(self, timeout: float) -> bool:
        if self.consume_goal_signal():
            return True
        if timeout <= 0:
            return False
        try:
            await asyncio.wait_for(self._goal_signal.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        if self._stop.is_set():
            return False
        return self.consume_goal_signal()

    def goal_age_ms(self) -> float | None:
        if self._last_goal_at <= 0:
            return None
        return max(0.0, (time.time() - self._last_goal_at) * 1000.0)

    def recent_goal_snapshots(self) -> list[SportsSnapshot]:
        """Return immutable snapshots that can seed the shared sports lane."""

        return [
            snapshot
            for snapshot in self._snapshots.values()
            if snapshot.last_goal_at is not None and snapshot.goal_team
        ]

    async def poll_once(self) -> bool:
        """Fetch and merge one global snapshot; exposed for deterministic tests."""

        self._reset_usage_if_needed()
        if not self.enabled or not self._active or not self._watch_targets:
            return False
        if self._requests_today >= self.daily_budget:
            self._last_error = "daily_budget_exhausted"
            return False
        self._requests_today += 1
        self._save_usage()
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(3.0, connect=1.0),
                limits=httpx.Limits(
                    max_connections=4,
                    max_keepalive_connections=2,
                    keepalive_expiry=60.0,
                ),
                trust_env=False,
            )
        started = time.perf_counter()
        try:
            response = await self._client.get(
                f"{self.base_url}/fixtures",
                params={"live": "all", "date": datetime.now(UTC).date().isoformat()},
                headers={"x-api-key": self.api_key, "accept": "application/json"},
            )
            self._http_status = response.status_code
            response.raise_for_status()
            self._last_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            self._last_poll_at = time.time()
            self._last_error = None
            self.merge_payload(response.json(), received_at=time.monotonic())
            return True
        except asyncio.CancelledError:
            raise
        except httpx.HTTPStatusError as exc:
            self._last_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            self._last_error = f"http_{exc.response.status_code}"
            if exc.response.status_code == 429:
                # A quota used outside this process must stop the shadow lane
                # even when its local persisted budget still has room.
                self._requests_today = self.daily_budget
                self._save_usage()
            return False
        except Exception:
            self._last_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            self._last_error = "request_failed"
            logger.debug("KickoffAPI shadow poll failed", exc_info=True)
            return False

    def merge_payload(self, payload: Any, *, received_at: float | None = None) -> None:
        rows = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            self._matched_events = 0
            return
        now = received_at if received_at is not None else time.monotonic()
        matched = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            home_data = row.get("homeTeam") if isinstance(row.get("homeTeam"), dict) else {}
            away_data = row.get("awayTeam") if isinstance(row.get("awayTeam"), dict) else {}
            home = str(home_data.get("name") or "") or None
            away = str(away_data.get("name") or "") or None
            target_key = self._target_for_teams(home, away)
            if target_key is None or not home or not away:
                continue
            matched += 1
            event_id = str(row.get("id") or "")
            if not event_id:
                continue
            provider_id = f"kickoff:{event_id}"
            status_short = str(row.get("statusShort") or "").upper()
            ended = status_short in self.ENDED_STATES
            live = status_short in self.LIVE_STATES and not ended
            score = self._score(row)
            old = self._snapshots.get(provider_id)
            goal_side = _score_change_goal(old.score if old else None, score)
            goal_team = home if goal_side == "home" else away if goal_side == "away" else None
            elapsed_value = row.get("elapsed")
            elapsed = f"{int(elapsed_value)}:00" if isinstance(elapsed_value, (int, float)) else None
            snapshot = SportsSnapshot(
                slug=target_key,
                league="soccer",
                home_team=home,
                away_team=away,
                status=str(row.get("statusLong") or status_short),
                live=live,
                ended=ended,
                score=score,
                period="FT" if ended else status_short or None,
                elapsed=None if ended else elapsed,
                updated_at=now,
                source="kickoff",
                provider_event_id=provider_id,
                event_type="score_change" if goal_side else None,
                goal_team=goal_team,
                last_goal_at=now if goal_team else old.last_goal_at if old else None,
                home_logo=str(home_data.get("logo") or "") or None,
                away_logo=str(away_data.get("logo") or "") or None,
            )
            self._snapshots[provider_id] = snapshot
            if goal_side:
                self._goal_events += 1
                self._last_goal_at = time.time()
                self._last_goal_home = home
                self._last_goal_away = away
                self._last_goal_score = score
                self._last_goal_team = goal_team
                self._goal_signal.set()
                self._begin_race(target_key, self._watch_targets[target_key], score, now)
        self._matched_events = matched
        self._resolve_pending_races(now)

    def _target_for_teams(self, home: str | None, away: str | None) -> str | None:
        if not home or not away:
            return None
        return next(
            (
                key
                for key, title in self._watch_targets.items()
                if _teams_match_title(home, away, title)
            ),
            None,
        )

    @staticmethod
    def _score(row: dict[str, Any]) -> str | None:
        home = row.get("goalsHome")
        away = row.get("goalsAway")
        try:
            if home is None or away is None:
                return None
            return f"{int(home)}-{int(away)}"
        except (TypeError, ValueError):
            return None

    def _begin_race(self, target_key: str, title: str, score: str | None, observed_at: float) -> None:
        if score is None or self._primary_lookup is None:
            return
        primary = self._primary_lookup(target_key, title)
        if self._score_reached(primary, score):
            primary_at = primary.last_goal_at if primary is not None else None
            delta_ms = max(0.0, (observed_at - primary_at) * 1000.0) if primary_at else None
            self._finish_race("primary", delta_ms)
            return
        self._pending_races[target_key] = (title, score, observed_at)

    def _resolve_pending_races(self, now: float) -> None:
        if self._primary_lookup is None:
            return
        for target_key, (title, score, kickoff_at) in list(self._pending_races.items()):
            primary = self._primary_lookup(target_key, title)
            if self._score_reached(primary, score):
                primary_at = primary.last_goal_at if primary is not None else None
                delta_ms = max(0.0, (primary_at - kickoff_at) * 1000.0) if primary_at else None
                self._finish_race("kickoff", delta_ms)
                self._pending_races.pop(target_key, None)
            elif now - kickoff_at > 5 * 60:
                self._pending_races.pop(target_key, None)

    @staticmethod
    def _score_reached(snapshot: SportsSnapshot | None, score: str) -> bool:
        current = _score_pair(snapshot.score if snapshot else None)
        target = _score_pair(score)
        return bool(current and target and current[0] >= target[0] and current[1] >= target[1])

    def _finish_race(self, winner: str, delta_ms: float | None) -> None:
        self._races += 1
        if winner == "kickoff":
            self._kickoff_wins += 1
        else:
            self._primary_wins += 1
        self._last_race_winner = winner
        self._last_race_delta_ms = round(delta_ms, 2) if delta_ms is not None else None

    async def _run(self) -> None:
        while not self._stop.is_set():
            if not self._active:
                self._active_event.clear()
                await self._active_event.wait()
                if self._stop.is_set():
                    return
            started = time.monotonic()
            await self.poll_once()
            cadence = self.poll_sec if self._matched_events else self.idle_poll_sec
            delay = max(0.1, cadence - (time.monotonic() - started))
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def _reset_usage_if_needed(self) -> None:
        today = datetime.now(UTC).date().isoformat()
        if today == self._usage_day:
            return
        self._usage_day = today
        self._requests_today = 0
        self._save_usage()

    def _load_usage(self) -> None:
        if self.usage_path is None:
            return
        try:
            payload = json.loads(self.usage_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if payload.get("date") == self._usage_day:
            try:
                self._requests_today = max(0, int(payload.get("requests", 0)))
            except (TypeError, ValueError):
                self._requests_today = 0

    def _save_usage(self) -> None:
        if self.usage_path is None:
            return
        try:
            self.usage_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.usage_path.with_suffix(f"{self.usage_path.suffix}.tmp")
            temporary.write_text(
                json.dumps({"date": self._usage_day, "requests": self._requests_today}),
                encoding="utf-8",
            )
            temporary.replace(self.usage_path)
        except OSError:
            logger.exception("Could not persist KickoffAPI shadow usage")
