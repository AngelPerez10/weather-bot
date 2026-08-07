from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
import unicodedata
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import websockets

logger = logging.getLogger(__name__)

# Soccer fixtures usually clear live boards ~2h after kickoff. Gamma often
# keeps moneyline open much longer with no ``ended`` flag, which used to leave
# "POR INICIAR / Fuera de vivo" rows stuck on the desk.
_POST_KICKOFF_STALE = timedelta(hours=2, minutes=30)


@dataclass(frozen=True)
class SportsSnapshot:
    slug: str | None
    league: str
    home_team: str | None
    away_team: str | None
    status: str
    live: bool
    ended: bool
    score: str | None
    period: str | None
    elapsed: str | None
    updated_at: float
    source: str = "polymarket"
    provider_event_id: str | None = None
    event_type: str | None = None
    goal_scorer: str | None = None
    goal_team: str | None = None
    last_goal_at: float | None = None
    # Score printed before this snapshot's goal delta. Used so the strategy
    # only arms lines that this goal just locked, not stale Overs at 100¢.
    previous_score: str | None = None
    home_logo: str | None = None
    away_logo: str | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any], updated_at: float) -> SportsSnapshot:
        home_logo = next(
            (str(payload.get(key)) for key in ("homeTeamLogo", "homeTeamIcon", "homeLogo") if payload.get(key)),
            None,
        )
        away_logo = next(
            (str(payload.get(key)) for key in ("awayTeamLogo", "awayTeamIcon", "awayLogo") if payload.get(key)),
            None,
        )
        status = str(payload.get("status") or "")
        period = str(payload.get("period")) if payload.get("period") is not None else None
        ended = bool(payload.get("ended")) or _description_means_finished(status, period)
        live = bool(payload.get("live")) and not ended
        return cls(
            slug=str(payload.get("slug")) if payload.get("slug") else None,
            league=str(payload.get("leagueAbbreviation") or payload.get("league") or ""),
            home_team=str(payload.get("homeTeam")) if payload.get("homeTeam") else None,
            away_team=str(payload.get("awayTeam")) if payload.get("awayTeam") else None,
            status=status,
            live=live,
            ended=ended,
            score=str(payload.get("score")) if payload.get("score") is not None else None,
            period="FT" if ended else period,
            elapsed=None if ended else (str(payload.get("elapsed")) if payload.get("elapsed") is not None else None),
            updated_at=updated_at,
            home_logo=home_logo,
            away_logo=away_logo,
        )


def _compact(value: str | None) -> str:
    folded = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii").casefold()
    return re.sub(r"[^a-z0-9]", "", folded)


_TEAM_NOISE_TOKENS = {
    "club",
    "fc",
    "fk",
    "cf",
    "afc",
    "sc",
    "ac",
    "as",
    "ss",
    "ud",
    "cd",
    "rc",
    "umf",
    "football",
    "team",
    "city",
    "united",
    "women",
    "womens",
    "ladies",
}


def _strip_provider_team_noise(value: str) -> str:
    """Drop Flashscore country tags and gender markers before matching."""

    cleaned = re.sub(r"\([^)]*\)", " ", value or "")
    # Flashscore appends a lone ``W`` for women's sides (``Breidablik W``).
    cleaned = re.sub(r"\b[Ww]\b", " ", cleaned)
    return cleaned.strip()


def _team_name_tokens(value: str | None) -> set[str]:
    folded = unicodedata.normalize("NFKD", _strip_provider_team_noise(value or ""))
    folded = folded.encode("ascii", "ignore").decode("ascii").casefold()
    return {
        token
        for token in re.findall(r"[a-z0-9]+", folded)
        if len(token) >= 4 and token not in _TEAM_NOISE_TOKENS
    }


def _tokens_close(left: str, right: str) -> bool:
    """Allow one-character transliteration drift (Aktobe vs Aqtöbe)."""

    if left == right:
        return True
    if abs(len(left) - len(right)) > 1:
        return False
    if min(len(left), len(right)) < 5:
        return False
    # Cheap Levenshtein for tiny strings: reject if more than one edit.
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) <= 1
    longer, shorter = (left, right) if len(left) > len(right) else (right, left)
    for index in range(len(longer)):
        if longer[:index] + longer[index + 1 :] == shorter:
            return True
    return False


def _team_matches_title(team: str | None, title: str) -> bool:
    if not team:
        return False
    cleaned_team = _strip_provider_team_noise(team)
    compact_team = _compact(cleaned_team)
    compact_title = _compact(title)
    if compact_team and compact_team in compact_title:
        return True
    # Provider and Polymarket names differ in harmless words (e.g. “Tigres
    # UANL” vs “Tigres de la UANL”).  A distinctive four-character token is
    # enough once the other team is also required by the caller.
    team_tokens = _team_name_tokens(cleaned_team)
    if any(token in compact_title for token in team_tokens):
        return True
    title_tokens = _team_name_tokens(title)
    return any(
        _tokens_close(team_token, title_token)
        for team_token in team_tokens
        for title_token in title_tokens
    )


def _teams_match_title(home: str | None, away: str | None, title: str) -> bool:
    return _team_matches_title(home, title) and _team_matches_title(away, title)


def _slug_aliases(value: str | None) -> set[str]:
    raw = (value or "").casefold().strip()
    aliases = {raw}
    for suffix in ("-more-markets", "-markets"):
        if raw.endswith(suffix):
            aliases.add(raw[: -len(suffix)])
    return {alias for alias in aliases if alias}


def _elapsed_seconds(value: str | None) -> int | None:
    if not value:
        return None
    pieces = value.strip().split(":")
    try:
        # Gamma reports soccer elapsed time as a plain minute (for example
        # ``"81"``), while the Push feed normally uses ``MM:SS``.
        if len(pieces) == 1:
            return int(float(pieces[0])) * 60
        if len(pieces) == 2:
            minutes, seconds = (int(piece) for piece in pieces)
            return minutes * 60 + seconds
        if len(pieces) == 3:
            hours, minutes, seconds = (int(piece) for piece in pieces)
            return hours * 3600 + minutes * 60 + seconds
    except ValueError:
        return None
    return None


def is_soccer_snapshot(snapshot: SportsSnapshot) -> bool:
    """Recognize soccer independently of Polymarket's league abbreviation."""

    league = snapshot.league.casefold().replace("-", "_")
    period = (snapshot.period or "").casefold().replace(" ", "")
    status = snapshot.status.casefold().replace(" ", "")
    soccer_periods = {
        "1h",
        "2h",
        "ht",
        "1t",
        "2t",
        "1st_half",
        "2nd_half",
        "first_half",
        "second_half",
        "halftime",
        "extra_time",
        "penaltyshootout",
        "penalty_shootout",
    }
    known_leagues = {
        "soccer",
        "futbol",
        "epl",
        "mls",
        "laliga",
        "liga_mx",
        "mex",
        "clf",
    }
    return league in known_leagues or period in soccer_periods or status in soccer_periods


def _snapshot_freshness_limit(snapshot: SportsSnapshot) -> float:
    # Sportradar Push is event-driven: a correctly mapped game may remain
    # silent for many minutes between goals/cards/period changes.  Expiring
    # it after 30-90 seconds made live games disappear from the dashboard.
    # Three hours covers regulation, extra time and ordinary stoppages; an
    # explicit ended packet still takes precedence immediately.
    if snapshot.source == "sportradar":
        return 3 * 60 * 60
    if snapshot.source in {"espn", "sofascore", "flashscore", "flashscore_direct"}:
        return 90.0
    return 30.0


def _score_total(score: str | None) -> int | None:
    pair = _score_pair(score)
    if pair is None:
        return None
    return pair[0] + pair[1]


def _prefer_score(*scores: str | None) -> str | None:
    """Pick the scoreline with the most goals; ignore blank/unknown values."""

    best: str | None = None
    best_total = -1
    for score in scores:
        total = _score_total(score)
        if total is None:
            continue
        if total > best_total:
            best = score
            best_total = total
    if best is not None:
        return best
    return next((score for score in scores if score), None)


def _period_rank(period: str | None) -> int:
    value = str(period or "").casefold().replace(" ", "").replace("-", "").replace("_", "")
    ranks = {
        "1h": 1,
        "1sthalf": 1,
        "ht": 2,
        "halftime": 2,
        "halftimebreak": 2,
        "2h": 3,
        "2ndhalf": 3,
        "et": 4,
        "aet": 5,
        "ft": 6,
        "final": 6,
        "fulltime": 6,
    }
    return ranks.get(value, 0)


def _is_halftime_period(period: str | None) -> bool:
    return _period_rank(period) == 2


def _canonicalize_match_clock(
    period: str | None,
    elapsed: str | None,
) -> tuple[str | None, str | None]:
    """Normalize half labels and pin HT to a stable clock.

    Flashscore often emits ``HT`` with no minute while ESPN still carries a
    first-half stoppage clock (``43:00``). Without pinning, the desk flickers
    between ``HT`` and ``HT · 43:00`` as providers take turns winning.
    """

    normalized = _normalized_soccer_period(period, elapsed)
    if _is_halftime_period(normalized or period):
        return "HT", "45:00"
    return normalized if normalized is not None else period, elapsed


def _coalesce_match_clock(
    period: str | None,
    elapsed: str | None,
    previous: SportsSnapshot | None,
) -> tuple[str | None, str | None]:
    """Keep the last useful half/clock when a sparse update omits them."""

    if previous is None:
        return _canonicalize_match_clock(period, elapsed)

    prev_period = previous.period
    prev_elapsed = previous.elapsed
    cur_rank = _period_rank(period)
    prev_rank = _period_rank(prev_period)

    if prev_rank > cur_rank:
        next_period = prev_period
    else:
        next_period = period or prev_period
    next_rank = _period_rank(next_period)

    # Only compare clocks that belong to the chosen half — never let a 1H
    # minute overwrite a 2H display (or the reverse via a stale high minute).
    candidates: list[str] = []
    if elapsed and _period_rank(period) == next_rank:
        candidates.append(elapsed)
    if prev_elapsed and prev_rank == next_rank:
        candidates.append(prev_elapsed)
    if candidates:
        next_elapsed = max(candidates, key=lambda value: _elapsed_seconds(value) or -1)
    else:
        next_elapsed = elapsed or (prev_elapsed if prev_rank == next_rank else None)
    return _canonicalize_match_clock(next_period, next_elapsed)


def _prefer_team_name(primary: str | None, other: str | None) -> str | None:
    """Pick a stable display name when providers disagree on the same club.

    Flashscore may say ``Bucaramanga`` while ESPN/Polymarket say
    ``Atlético Bucaramanga``. Prefer the longer form when one is clearly an
    alias of the other; otherwise keep ``primary``.
    """

    left = (primary or "").strip() or None
    right = (other or "").strip() or None
    if not left:
        return right
    if not right or left == right:
        return left
    left_key = _compact(left)
    right_key = _compact(right)
    if left_key and right_key and (left_key in right_key or right_key in left_key):
        return left if len(left) >= len(right) else right
    return left


def _teams_from_fixture_title(title: str | None) -> tuple[str | None, str | None]:
    """Extract ``Home`` / ``Away`` from a Polymarket ``A vs B: …`` market title."""

    raw = (title or "").strip()
    if not raw:
        return None, None
    head = raw
    for sep in (" — ", " – ", ":", " - "):
        if sep in head:
            left, _right = head.split(sep, 1)
            if re.search(r"\bvs\.?\b", left, flags=re.IGNORECASE):
                head = left.strip()
                break
    parts = re.split(r"\s+vs\.?\s+", head, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        return None, None
    home = parts[0].strip() or None
    away = re.split(r"\s*[·|]\s*", parts[1].strip(), maxsplit=1)[0].strip() or None
    return home, away


def _is_hotlink_logo(url: str | None) -> bool:
    if not url:
        return True
    host = url.casefold()
    return "sofascore.com" in host


def flashscore_event_id(provider_event_id: str | None) -> str | None:
    """Extract Flashscore's short match id from ``fs:…`` or a bare id."""

    raw = (provider_event_id or "").strip()
    if raw.lower().startswith("fs:"):
        raw = raw[3:].strip()
    if re.fullmatch(r"[A-Za-z0-9]{4,16}", raw or ""):
        return raw
    return None


def flashscore_match_url(provider_event_id: str | None) -> str | None:
    """Direct Flashscore match page (``/match/{id}/`` redirects to the SPA)."""

    event_id = flashscore_event_id(provider_event_id)
    if not event_id:
        return None
    return f"https://www.flashscore.com/match/{event_id}/"


def _prefer_logo(primary: str | None, other: str | None) -> str | None:
    """Prefer browser-loadable badges over SofaScore hotlinks that 404."""

    left = (primary or "").strip() or None
    right = (other or "").strip() or None
    if left and not _is_hotlink_logo(left):
        return left
    if right and not _is_hotlink_logo(right):
        return right
    return left or right


def _with_richest_match_clock(
    selected: SportsSnapshot,
    snapshots: list[SportsSnapshot],
) -> SportsSnapshot:
    """Keep score from ``selected`` but borrow half/clock/logos/names nearby.

    Flashscore often wins on freshness/score while omitting elapsed or badges.
    Without merging, the panel flickers blank clocks, resizing crests, and
    short team aliases (``Bucaramanga`` vs ``Atlético Bucaramanga``).
    Also keep the newest ``last_goal_at`` among siblings. Same-score packets
    must not wipe a Flashscore wake; a fresher higher scoreline without a
    stamp still inherits a recent sibling stamp when the score delta proves
    a goal just printed.
    """

    period = selected.period
    elapsed = selected.elapsed
    home_logo = selected.home_logo
    away_logo = selected.away_logo
    home_team = selected.home_team
    away_team = selected.away_team
    goal_team = selected.goal_team
    last_goal_at = selected.last_goal_at
    goal_scorer = selected.goal_scorer
    event_type = selected.event_type
    # Keep a Flashscore mid even when ESPN/Push wins on score freshness so
    # Cabina can open the live board without a Google search detour.
    provider_event_id = selected.provider_event_id
    if flashscore_event_id(provider_event_id) is None:
        for snapshot in snapshots:
            if snapshot is selected:
                continue
            fs_id = flashscore_event_id(snapshot.provider_event_id)
            if fs_id is not None:
                provider_event_id = f"fs:{fs_id}"
                break
    selected_total = _score_total(selected.score)
    for snapshot in snapshots:
        if snapshot is selected:
            continue
        period, elapsed = _coalesce_match_clock(period, elapsed, snapshot)
        home_logo = _prefer_logo(home_logo, snapshot.home_logo)
        away_logo = _prefer_logo(away_logo, snapshot.away_logo)
        home_team = _prefer_team_name(home_team, snapshot.home_team)
        away_team = _prefer_team_name(away_team, snapshot.away_team)
        sibling_total = _score_total(snapshot.score)
        if snapshot.last_goal_at is None:
            continue
        if last_goal_at is not None and snapshot.last_goal_at <= last_goal_at:
            continue
        same_score = selected_total is not None and sibling_total == selected_total
        score_advanced = (
            selected_total is not None
            and sibling_total is not None
            and selected_total > sibling_total
            and _score_change_goal(snapshot.score, selected.score) is not None
        )
        if not (same_score or score_advanced):
            continue
        last_goal_at = snapshot.last_goal_at
        if score_advanced and selected.last_goal_at is None:
            # Prefer the side that produced the newer printed scoreline.
            side = _score_change_goal(snapshot.score, selected.score)
            if side == "home":
                goal_team = selected.home_team or snapshot.goal_team or goal_team
            elif side == "away":
                goal_team = selected.away_team or snapshot.goal_team or goal_team
            else:
                goal_team = snapshot.goal_team or goal_team
            last_goal_at = max(snapshot.last_goal_at, selected.updated_at)
            event_type = "score_change"
        else:
            goal_team = snapshot.goal_team or goal_team
            event_type = snapshot.event_type or event_type
        goal_scorer = snapshot.goal_scorer or goal_scorer
    if (
        period == selected.period
        and elapsed == selected.elapsed
        and home_logo == selected.home_logo
        and away_logo == selected.away_logo
        and home_team == selected.home_team
        and away_team == selected.away_team
        and goal_team == selected.goal_team
        and last_goal_at == selected.last_goal_at
        and goal_scorer == selected.goal_scorer
        and event_type == selected.event_type
        and provider_event_id == selected.provider_event_id
    ):
        period, elapsed = _canonicalize_match_clock(period, elapsed)
        if period == selected.period and elapsed == selected.elapsed:
            return selected
    else:
        period, elapsed = _canonicalize_match_clock(period, elapsed)
    return replace(
        selected,
        period=period,
        elapsed=elapsed,
        home_logo=home_logo,
        away_logo=away_logo,
        home_team=home_team,
        away_team=away_team,
        goal_team=goal_team,
        last_goal_at=last_goal_at,
        goal_scorer=goal_scorer,
        event_type=event_type,
        provider_event_id=provider_event_id,
    )


def _best_score_snapshot(
    snapshots: list[SportsSnapshot],
    *,
    now: float,
) -> SportsSnapshot | None:
    """Prefer a finished scoreline when any provider reports FT, else live."""

    del now  # kept for call-site compatibility
    if not snapshots:
        return None
    # A stale Polymarket ``live`` packet must not outrank ESPN/SofaScore FT.
    ended = [snapshot for snapshot in snapshots if snapshot_means_finished(snapshot)]
    if ended:
        pool = ended
    else:
        live = [snapshot for snapshot in snapshots if snapshot.live and not snapshot.ended]
        pool = live or snapshots
    selected = max(
        pool,
        key=lambda snapshot: (
            _score_total(snapshot.score) if _score_total(snapshot.score) is not None else -1,
            snapshot.last_goal_at or 0.0,
            snapshot.updated_at,
        ),
    )
    # Borrow clocks from every matching provider, not only the winning pool —
    # Flashscore often wins freshness while ESPN still holds ``2H · mm:ss``.
    return _with_richest_match_clock(selected, snapshots)


def snapshot_means_finished(snapshot: SportsSnapshot) -> bool:
    return bool(snapshot.ended) or _description_means_finished(snapshot.status, snapshot.period)


def watchlist_match_finished(
    match: dict[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    if match.get("ended") is True:
        return True
    if _description_means_finished(
        str(match.get("status") or "") or None,
        str(match.get("period") or "") or None,
    ):
        return True
    # After kickoff + buffer, a non-live row is treated as finished even when
    # Gamma still lists the moneyline as active (common for settled props).
    if match.get("live") is True:
        return False
    starts_at_raw = match.get("start_time")
    if not starts_at_raw:
        return False
    try:
        starts_at = datetime.fromisoformat(str(starts_at_raw).replace("Z", "+00:00"))
        if starts_at.tzinfo is None:
            starts_at = starts_at.replace(tzinfo=UTC)
    except ValueError:
        return False
    reference = now if now is not None else datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)
    return starts_at <= reference - _POST_KICKOFF_STALE


def is_snapshot_live(snapshot: SportsSnapshot) -> bool:
    """Return whether a fresh snapshot represents an in-progress match."""

    if (
        not snapshot.live
        or snapshot_means_finished(snapshot)
        or time.monotonic() - snapshot.updated_at > _snapshot_freshness_limit(snapshot)
    ):
        return False
    live_labels = {
        "live",
        "inprogress",
        "in_progress",
        "running",
        "1h",
        "2h",
        "ht",
        "1st_half",
        "2nd_half",
        "halftime",
        "overtime",
        "penaltyshootout",
        "penalty_shootout",
    }
    # Polymarket's socket is inconsistent across leagues: some messages put
    # ``1H``/``2H`` in `status`, while others put it only in `period`.  The
    # explicit live/ended flags remain authoritative, so accept either field.
    status = snapshot.status.casefold().replace(" ", "")
    period = (snapshot.period or "").casefold().replace(" ", "")
    return status in live_labels or period in live_labels


def is_live_and_late(snapshot: SportsSnapshot, *, goal_window_seconds: float = 0.0) -> bool:
    """Require a live game and a terminal period/time signal.

    The price threshold alone is not enough for sports.  Period and elapsed
    formats follow Polymarket's public sports feed (Q4/2H/End 8, etc.).
    Unknown formats are intentionally rejected until we can classify them.
    """

    if not is_snapshot_live(snapshot):
        return False

    league = snapshot.league.casefold()
    period = (snapshot.period or "").casefold().replace(" ", "")
    elapsed = _elapsed_seconds(snapshot.elapsed)

    if is_soccer_snapshot(snapshot):
        # Sportradar is normally first, but Polymarket's sports socket can
        # occasionally deliver the score change first. Whichever trusted
        # live feed wins the race should open the same low-latency path.
        recent_goal = (
            goal_window_seconds > 0.0
            and snapshot.last_goal_at is not None
            and time.monotonic() - snapshot.last_goal_at <= goal_window_seconds
        )
        return recent_goal or (period in {"2h", "2t"} and elapsed is not None and elapsed >= 75 * 60)
    if league in {"nba", "wnba", "cbb", "ncaab", "basketball"}:
        return period in {"q4", "4q"} and elapsed is not None and elapsed <= 6 * 60
    if league in {"nfl", "cfb", "football"}:
        return period in {"q4", "4q"} and elapsed is not None and elapsed <= 8 * 60
    if league in {"nhl", "hockey"}:
        return period in {"3p", "p3"} and elapsed is not None and elapsed <= 8 * 60
    if league in {"mlb", "baseball"}:
        return period.startswith("end8") or period.startswith("end9")
    if league in {"tennis"}:
        return period in {"3/3", "5/5"}
    return False


class SportsFeed:
    """Reconnectable listener for Polymarket's unauthenticated sports feed."""

    def __init__(
        self,
        url: str = "wss://sports-api.polymarket.com/ws",
        *,
        manual_only: bool = False,
        score_checkpoint_path: Path | str | None = None,
        goal_window_seconds: float = 90.0,
    ) -> None:
        self.url = url
        self.manual_only = manual_only
        self._snapshots: list[SportsSnapshot] = []
        self._watch_targets: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._external: SportradarFeed | None = None
        self._goal_signal = asyncio.Event()
        self._last_goal_monotonic = 0.0
        self._polymarket_goal_events = 0
        self._gamma_goal_events = 0
        self._score_checkpoint_path = Path(score_checkpoint_path) if score_checkpoint_path else None
        self._goal_window_seconds = max(1.0, goal_window_seconds)
        self._score_checkpoints: dict[str, dict[str, Any]] = {}
        self._last_score_checkpoint_write = 0.0
        self._load_score_checkpoints()

    def _load_score_checkpoints(self) -> None:
        if self._score_checkpoint_path is None:
            return
        try:
            payload = json.loads(self._score_checkpoint_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        scores = payload.get("scores") if isinstance(payload, dict) else None
        if isinstance(scores, dict):
            self._score_checkpoints = {
                str(key): dict(value)
                for key, value in scores.items()
                if isinstance(value, dict)
            }

    @staticmethod
    def _score_checkpoint_key(snapshot: SportsSnapshot) -> str:
        aliases = sorted(_slug_aliases(snapshot.slug), key=len)
        if aliases:
            return aliases[0]
        return _compact(f"{snapshot.home_team or ''}-{snapshot.away_team or ''}")

    def _checkpoint_for(self, snapshot: SportsSnapshot) -> dict[str, Any] | None:
        return self._score_checkpoints.get(self._score_checkpoint_key(snapshot))

    def _save_score_checkpoint(self, snapshot: SportsSnapshot) -> None:
        if self._score_checkpoint_path is None or not snapshot.score:
            return
        key = self._score_checkpoint_key(snapshot)
        previous = self._score_checkpoints.get(key) or {}
        last_goal_ts = previous.get("last_goal_ts")
        if snapshot.last_goal_at is not None:
            last_goal_ts = time.time() - max(0.0, time.monotonic() - snapshot.last_goal_at)
        elif snapshot.event_type == "score_correction":
            last_goal_ts = None
        now_wall = time.time()
        record = {
            "score": snapshot.score,
            "home_team": snapshot.home_team,
            "away_team": snapshot.away_team,
            "goal_team": snapshot.goal_team if snapshot.last_goal_at is not None else previous.get("goal_team"),
            "last_goal_ts": last_goal_ts,
            # This is a last-seen heartbeat, not only a score-change time. It
            # lets a quick process restart distinguish a recent missed goal
            # from a stale score observed after a long outage.
            "updated_ts": now_wall,
        }
        # Provider flaps (team alias / logo churn) must not rewrite the JSON
        # every cycle. Only score/goal identity matters for restart recovery;
        # otherwise the entry loop blocks on pathlib writes and the desk feels
        # ~1 minute late while a human watching Flashscore is already done.
        persist_keys = ("score", "goal_team", "last_goal_ts")
        changed = any(previous.get(item) != record.get(item) for item in persist_keys)
        self._score_checkpoints[key] = record
        since_write = time.monotonic() - self._last_score_checkpoint_write
        if changed:
            # Coalesce rival feed flaps around the same goal.
            if since_write < 0.5:
                return
        elif since_write < 30.0:
            return
        try:
            self._score_checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._score_checkpoint_path.with_suffix(
                f"{self._score_checkpoint_path.suffix}.tmp"
            )
            temporary.write_text(
                json.dumps({"scores": self._score_checkpoints}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary.replace(self._score_checkpoint_path)
            self._last_score_checkpoint_write = time.monotonic()
        except OSError:
            logger.exception("Could not persist sports score checkpoints")

    def attach_external(self, external: SportradarFeed | None) -> None:
        self._external = external

    def set_watch_targets(self, targets: dict[str, str]) -> None:
        normalized = {str(key).casefold(): str(title) for key, title in targets.items() if key and title}
        if normalized == self._watch_targets:
            return
        self._watch_targets = normalized
        if self.manual_only:
            self._snapshots = [snapshot for snapshot in self._snapshots if self._matches_watch(snapshot)]
            if not self._snapshots:
                self._goal_signal.clear()

    def set_external_watch_targets(self, targets: dict[str, str]) -> None:
        """Limit the paid feed to fixtures whose Polymarket clock has started."""

        if self._external is not None:
            self._external.set_watch_targets(targets)

    def set_external_active(self, active: bool) -> None:
        if self._external is not None:
            self._external.set_active(active)

    def _matches_watch(self, snapshot: SportsSnapshot) -> bool:
        if not self.manual_only:
            return True
        if not self._watch_targets:
            return False
        snapshot_aliases = _slug_aliases(snapshot.slug)
        if any(snapshot_aliases.intersection(_slug_aliases(key)) for key in self._watch_targets):
            return True
        return bool(
            snapshot.home_team
            and snapshot.away_team
            and any(
                _teams_match_title(snapshot.home_team, snapshot.away_team, title)
                for title in self._watch_targets.values()
            )
        )

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run())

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
        return self.consume_goal_signal()

    def goal_age_ms(self) -> float | None:
        if self._last_goal_monotonic <= 0:
            return None
        return max(0.0, (time.monotonic() - self._last_goal_monotonic) * 1000.0)

    async def stop(self) -> None:
        self._stop.set()
        self._push_connected = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def snapshot_for(
        self,
        event_slug: str,
        title: str,
        *,
        track_external: bool = True,
    ) -> SportsSnapshot | None:
        local = self._local_snapshot_for(event_slug, title)
        if self._external is not None:
            external = self._external.snapshot_for(event_slug, title, register=track_external)
            if external is not None:
                # Fast score feeds often omit badge URLs. Gamma already
                # carries Polymarket's team badges, so retain that identity
                # data while using the external score and clock.
                external = replace(
                    external,
                    slug=external.slug or (local.slug if local else None) or event_slug or None,
                    home_logo=external.home_logo or (local.home_logo if local else None),
                    away_logo=external.away_logo or (local.away_logo if local else None),
                    period=external.period or (local.period if local else None),
                    elapsed=external.elapsed or (local.elapsed if local else None),
                )
                # Goal hot path already woke from the provider poll. Skip
                # re-seeding here so we do not pay checkpoint disk I/O before
                # the CLOB ask hunt.
                if track_external:
                    self.seed_snapshot(external)
                    tracked = self._local_snapshot_for(event_slug, title)
                    if tracked is not None and tracked.source == external.source:
                        external = tracked
                # Polymarket score changes are a fallback when a Sportradar
                # trial stream updates the score but omits the goal event.
                # Never let an older local score overwrite a higher external
                # scoreline (for example ESPN already at 1-1 while Gamma is
                # still publishing the previous 0-1 with a recent goal stamp).
                if local and local.last_goal_at is not None and (
                    external.last_goal_at is None or local.last_goal_at > external.last_goal_at
                ):
                    local_total = _score_total(local.score)
                    external_total = _score_total(external.score)
                    if (
                        local_total is not None
                        and (external_total is None or local_total >= external_total)
                    ):
                        return replace(
                            external,
                            score=local.score or external.score,
                            event_type=local.event_type,
                            goal_team=local.goal_team or external.goal_team,
                            goal_scorer=local.goal_scorer or external.goal_scorer,
                            last_goal_at=local.last_goal_at,
                        )
                return external
        return local

    def _local_snapshot_for(self, event_slug: str, title: str) -> SportsSnapshot | None:
        aliases = _slug_aliases(event_slug)
        for snapshot in reversed(self._snapshots):
            if snapshot.slug and aliases.intersection(_slug_aliases(snapshot.slug)):
                return snapshot
            if snapshot.home_team and snapshot.away_team:
                if _teams_match_title(snapshot.home_team, snapshot.away_team, title):
                    return snapshot
        return None

    def seed_snapshot(self, snapshot: SportsSnapshot) -> None:
        """Merge a polled match state as a baseline/fallback.

        The first state after a restart establishes the score without
        pretending that an old goal just happened.  Later score changes are
        processed normally, so Gamma can still wake the goal lane when the
        Polymarket socket misses an update.
        """

        if not self._matches_watch(snapshot):
            return
        previous = self._local_snapshot_for(
            snapshot.slug or "",
            f"{snapshot.home_team or ''} vs {snapshot.away_team or ''}",
        )
        if previous is not None:
            same_state = (
                previous.score == snapshot.score
                and previous.period == snapshot.period
                and previous.live == snapshot.live
                and previous.ended == snapshot.ended
                and previous.source == snapshot.source
            )
            # run_cycle executes five times a second. One fallback refresh
            # every five seconds is enough to prevent a quiet socket from
            # making a live match look stale without filling the ring buffer.
            if same_state and snapshot.updated_at - previous.updated_at < 5.0:
                return
        self._remember_snapshot(snapshot)

    def _remember_snapshot(self, snapshot: SportsSnapshot) -> None:
        if not self._matches_watch(snapshot):
            return
        previous = self._local_snapshot_for(
            snapshot.slug or "",
            f"{snapshot.home_team or ''} vs {snapshot.away_team or ''}",
        )
        checkpoint = self._checkpoint_for(snapshot)
        checkpoint_recent = False
        if checkpoint is not None:
            try:
                checkpoint_recent = (
                    0.0
                    <= time.time() - float(checkpoint.get("updated_ts") or 0.0)
                    <= self._goal_window_seconds + 10.0
                )
            except (TypeError, ValueError):
                checkpoint_recent = False
        previous_score = (
            previous.score
            if previous
            else str(checkpoint.get("score"))
            if checkpoint and checkpoint.get("score") and checkpoint_recent
            else None
        )
        goal_team = _score_change_goal(previous_score, snapshot.score)
        score_rollback = _score_rolled_back(previous_score, snapshot.score)
        if goal_team and snapshot.live and not snapshot.ended:
            snapshot = replace(
                snapshot,
                event_type="score_change",
                goal_team=(snapshot.home_team if goal_team == "home" else snapshot.away_team),
                last_goal_at=snapshot.updated_at,
                previous_score=previous_score,
            )
            self._last_goal_monotonic = snapshot.updated_at
            self._goal_signal.set()
            source = (snapshot.source or "polymarket").casefold()
            # External providers already count on SportradarFeed; only tally
            # Polymarket WS and Gamma fallbacks here so the desk can compare.
            if source == "gamma":
                self._gamma_goal_events += 1
            elif source == "polymarket":
                self._polymarket_goal_events += 1
        elif score_rollback:
            snapshot = replace(
                snapshot,
                event_type="score_correction",
                goal_team=None,
                goal_scorer=None,
                last_goal_at=None,
            )
            self._goal_signal.clear()
            self._last_goal_monotonic = 0.0
        elif previous is None and checkpoint and checkpoint.get("score") == snapshot.score:
            try:
                goal_age = time.time() - float(checkpoint.get("last_goal_ts") or 0.0)
            except (TypeError, ValueError):
                goal_age = self._goal_window_seconds + 1.0
            if 0.0 <= goal_age <= self._goal_window_seconds and checkpoint.get("goal_team"):
                restored_goal_at = time.monotonic() - goal_age
                snapshot = replace(
                    snapshot,
                    event_type="score_change",
                    goal_team=str(checkpoint["goal_team"]),
                    last_goal_at=restored_goal_at,
                )
                self._last_goal_monotonic = restored_goal_at
                self._goal_signal.set()
        elif (
            previous is not None
            and previous.score == snapshot.score
            and previous.last_goal_at is not None
            and snapshot.last_goal_at is None
        ):
            # Providers often emit a score update followed immediately by a
            # clock/status update with the same score. Keep the goal context;
            # otherwise that second packet erases the trigger before the
            # 100ms confirmation/order cycle can read it.
            snapshot = replace(
                snapshot,
                event_type=previous.event_type,
                goal_team=previous.goal_team,
                goal_scorer=previous.goal_scorer,
                last_goal_at=previous.last_goal_at,
            )
        self._snapshots.append(snapshot)
        self._snapshots = self._snapshots[-5000:]
        self._save_score_checkpoint(snapshot)

    def health(self) -> dict[str, Any]:
        return {
            "polymarket_goal_events": self._polymarket_goal_events,
            "gamma_goal_events": self._gamma_goal_events,
            "snapshots": len(self._snapshots),
            "watch_targets": len(self._watch_targets),
            "external_attached": self._external is not None,
            "connected_task": self._task is not None and not self._task.done(),
        }

    def is_live_and_late(
        self,
        event_slug: str,
        title: str,
        *,
        goal_window_seconds: float = 0.0,
    ) -> bool:
        snapshot = self.snapshot_for(event_slug, title)
        return snapshot is not None and is_live_and_late(snapshot, goal_window_seconds=goal_window_seconds)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    self.url,
                    # The sports gateway may be quiet between score events.
                    # Protocol pings keep NAT/LB state alive while its text
                    # "ping" messages below retain application heartbeat
                    # compatibility.
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=10,
                    compression=None,
                ) as socket:
                    async for raw in socket:
                        if self._stop.is_set():
                            return
                        if raw == "ping":
                            await socket.send("pong")
                            continue
                        try:
                            payload = json.loads(raw)
                        except (TypeError, json.JSONDecodeError):
                            continue
                        if not isinstance(payload, dict):
                            continue
                        self._remember_snapshot(SportsSnapshot.from_payload(payload, asyncio.get_running_loop().time()))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Sports feed disconnected; retrying")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass


def _external_status_live(status: str | None, match_status: str | None) -> tuple[bool, bool]:
    values = {str(status or "").casefold(), str(match_status or "").casefold()}
    ended = bool(
        values.intersection(
            {
                "ended",
                "closed",
                "cancelled",
                "postponed",
                "abandoned",
                "finished",
                "final",
                "ft",
                "aet",
                "ended_regular_time",
            }
        )
    ) or any(_description_means_finished(value) for value in values if value)
    live = not ended and bool(
        values.intersection(
            {
                "live",
                "inprogress",
                "in_progress",
                "1st_half",
                "2nd_half",
                "halftime",
                "overtime",
                "penalty_shootout",
            }
        )
    )
    return live, ended


def _external_period(match_status: str | None) -> str | None:
    value = str(match_status or "").casefold().replace(" ", "_")
    if value in {"1st_half", "first_half"}:
        return "1H"
    if value in {"2nd_half", "second_half"}:
        return "2H"
    if "penalty" in value:
        return "penaltyshootout"
    if value in {"halftime", "half_time"}:
        return "HT"
    return value or None


def _normalized_soccer_period(period: str | None, elapsed: str | None) -> str | None:
    """Turn provider prose such as ``in progress`` into a useful half label."""

    value = str(period or "").casefold().replace("-", "_").replace(" ", "_")
    aliases = {
        "1st_half": "1H",
        "first_half": "1H",
        "2nd_half": "2H",
        "second_half": "2H",
        "halftime": "HT",
        "half_time": "HT",
        "ht": "HT",
        "half_time_break": "HT",
        "halftime_break": "HT",
    }
    if value in aliases:
        return aliases[value]
    if value in {"inprogress", "in_progress", "live", "running", "started"}:
        elapsed_seconds = _elapsed_seconds(elapsed)
        if elapsed_seconds is not None:
            return "1H" if elapsed_seconds <= 45 * 60 else "2H"
        return None
    return period


def _external_elapsed(status: dict[str, Any], event: dict[str, Any]) -> str | None:
    clock = event.get("match_clock") or status.get("match_clock")
    if clock:
        return str(clock)
    match_time = event.get("match_time")
    if match_time is None:
        match_time = status.get("match_time")
    if match_time is None:
        return None
    try:
        return f"{int(float(match_time))}:00"
    except (TypeError, ValueError):
        return None


def _external_score(status: dict[str, Any], event: dict[str, Any]) -> str | None:
    home = event.get("home_score", status.get("home_score"))
    away = event.get("away_score", status.get("away_score"))
    if home is None or away is None:
        return None
    return f"{home}-{away}"


def _curl_json(url: str) -> tuple[int, Any]:
    """Fetch JSON through curl when a provider blocks Python TLS fingerprints."""

    marker = b"\n__SCORE_HTTP_STATUS__:"
    completed = subprocess.run(
        [
            "curl",
            "-sS",
            "-L",
            "--max-time",
            "5",
            "-A",
            "curl/8.0",
            "-H",
            "Accept: application/json",
            "-H",
            "Referer: https://www.sofascore.com/",
            "-o",
            "-",
            "-w",
            "\n__SCORE_HTTP_STATUS__:%{http_code}",
            url,
        ],
        capture_output=True,
        check=False,
        timeout=8,
    )
    output = completed.stdout
    if marker not in output:
        raise RuntimeError("score_fallback_curl_no_status")
    body, status_raw = output.rsplit(marker, 1)
    try:
        status = int(status_raw.strip())
    except ValueError as exc:
        raise RuntimeError("score_fallback_curl_bad_status") from exc
    return status, json.loads(body.decode("utf-8"))


def _sofascore_score(event: dict[str, Any]) -> str | None:
    def current_score(value: Any) -> Any:
        if isinstance(value, dict):
            return value.get("current", value.get("display", value.get("normaltime")))
        return value

    home = current_score(event.get("homeScore"))
    away = current_score(event.get("awayScore"))
    if home is None or away is None:
        return None
    return f"{home}-{away}"


def _normalize_espn_event(event: dict[str, Any]) -> dict[str, Any]:
    """Convert ESPN's scoreboard shape to the compact fallback shape."""

    competition = next(
        (item for item in (event.get("competitions") or []) if isinstance(item, dict)),
        {},
    )
    status = competition.get("status") if isinstance(competition.get("status"), dict) else event.get("status") or {}
    competitors = [item for item in (competition.get("competitors") or []) if isinstance(item, dict)]
    home = next((item for item in competitors if item.get("homeAway") == "home"), None)
    away = next((item for item in competitors if item.get("homeAway") == "away"), None)

    def team_payload(item: dict[str, Any] | None) -> dict[str, Any]:
        team = item.get("team") if isinstance(item, dict) and isinstance(item.get("team"), dict) else {}
        return {
            "id": team.get("id"),
            "name": team.get("displayName") or team.get("name") or team.get("shortDisplayName"),
            "logo": team.get("logo"),
        }

    status_type = status.get("type") if isinstance(status.get("type"), dict) else {}
    state = str(status_type.get("state") or "").casefold()
    completed = bool(status_type.get("completed"))
    description = str(status_type.get("description") or status_type.get("detail") or "")
    clock = status.get("clock")
    finished = (
        completed
        or state in {"post", "final"}
        or _description_means_finished(description)
    )
    return {
        "id": event.get("id") or competition.get("id"),
        "slug": event.get("slug"),
        "status": {
            "type": "finished" if finished else "inprogress" if state == "in" else "scheduled",
            "description": description or ("Full-Time" if finished else ""),
            "clock": clock,
        },
        "homeTeam": team_payload(home),
        "awayTeam": team_payload(away),
        "homeScore": {"current": home.get("score")} if home is not None else {},
        "awayScore": {"current": away.get("score")} if away is not None else {},
        "_elapsed_seconds": clock,
    }


def _sofascore_period(description: str) -> str | None:
    value = description.casefold().strip()
    if re.search(r"\b(full[-\s]?time|finished|final|ended|a\.?e\.?t\.?)\b", value) or value in {
        "ft",
        "aet",
    }:
        return "FT"
    if "1st" in value or "first" in value:
        return "1H"
    if "2nd" in value or "second" in value:
        return "2H"
    compact = value.replace("-", "").replace("_", "").replace(" ", "")
    if compact in {"ht", "halftime", "halftimebreak"} or (
        "half" in value and ("break" in value or "time" in value)
    ):
        return "HT"
    if "extra" in value:
        return "extra_time"
    return value or None


def _description_means_finished(description: str | None, period: str | None = None) -> bool:
    period_key = str(period or "").casefold().replace(" ", "").replace("-", "").replace("_", "")
    if period_key in {"ft", "final", "aet", "ended", "finished", "fulltime"}:
        return True
    value = str(description or "").casefold()
    return bool(re.search(r"\b(full[-\s]?time|finished|final|ended|a\.?e\.?t\.?)\b", value))


def _sofascore_elapsed(event: dict[str, Any], period: str | None) -> str | None:
    if _is_halftime_period(period):
        return "45:00"
    time_payload = event.get("time") if isinstance(event.get("time"), dict) else {}
    start = time_payload.get("currentPeriodStartTimestamp")
    played = time_payload.get("played")
    if start is None and played is None and event.get("_elapsed_seconds") is None:
        return None
    if start is None:
        try:
            if played is not None:
                elapsed = max(0, int(float(played)))
            else:
                elapsed = max(0, int(float(event.get("_elapsed_seconds"))))
        except (TypeError, ValueError):
            return None
        # ESPN exposes the clock as seconds in the current period for some
        # competitions and as total elapsed seconds for others.
        if period == "2H" and elapsed < 45 * 60:
            elapsed += 45 * 60
    else:
        try:
            elapsed = max(0, int(time.time() - float(start)))
        except (TypeError, ValueError):
            return None
        if period == "2H":
            elapsed += 45 * 60
    return f"{elapsed // 60}:{elapsed % 60:02d}"


def _score_pair(score: str | None) -> tuple[int, int] | None:
    if not score:
        return None
    match = re.search(r"(\d+)\s*[-:]\s*(\d+)", score)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _score_change_goal(old_score: str | None, new_score: str | None) -> str | None:
    """Return which side scored when the printed scoreline advances.

    Single-side bumps are preferred. When a poll jumps both sides at once
    (for example ``1-0`` -> ``2-1``), wake on the larger delta so the goal
    lane still fires instead of waiting for a later one-sided packet.
    """

    old = _score_pair(old_score)
    new = _score_pair(new_score)
    if old is None or new is None or old == new:
        return None
    home_delta = new[0] - old[0]
    away_delta = new[1] - old[1]
    if home_delta <= 0 and away_delta <= 0:
        return None
    if home_delta > 0 and away_delta <= 0:
        return "home"
    if away_delta > 0 and home_delta <= 0:
        return "away"
    return "home" if home_delta >= away_delta else "away"


def _score_rolled_back(old_score: str | None, new_score: str | None) -> bool:
    """Return True when a provider retracts a previously reported goal."""
    old = _score_pair(old_score)
    new = _score_pair(new_score)
    return bool(
        old is not None
        and new is not None
        and (new[0] < old[0] or new[1] < old[1])
    )


def _schedule_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("schedules", "schedule", "sport_events", "events"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _schedule_event(item: dict[str, Any]) -> dict[str, Any]:
    event = item.get("sport_event")
    return event if isinstance(event, dict) else item


def _team_details(event: dict[str, Any]) -> tuple[str | None, str | None, str | None, str | None]:
    competitors = event.get("competitors")
    if not isinstance(competitors, list):
        return None, None, None, None
    home: str | None = None
    away: str | None = None
    home_logo: str | None = None
    away_logo: str | None = None
    for competitor in competitors:
        if not isinstance(competitor, dict):
            continue
        name = competitor.get("name") or competitor.get("short_name")
        if not name:
            continue
        qualifier = str(competitor.get("qualifier") or "").casefold()
        if qualifier == "home":
            home = str(name)
            home_logo = next(
                (str(competitor.get(key)) for key in ("logo", "logo_url", "icon", "image") if competitor.get(key)),
                None,
            )
        elif qualifier == "away":
            away = str(name)
            away_logo = next(
                (str(competitor.get(key)) for key in ("logo", "logo_url", "icon", "image") if competitor.get(key)),
                None,
            )
    if home is None and competitors:
        first = competitors[0]
        if isinstance(first, dict) and first.get("name"):
            home = str(first["name"])
            home_logo = next(
                (str(first.get(key)) for key in ("logo", "logo_url", "icon", "image") if first.get(key)),
                home_logo,
            )
    if away is None and len(competitors) > 1:
        second = competitors[1]
        if isinstance(second, dict) and second.get("name"):
            away = str(second["name"])
            away_logo = next(
                (str(second.get(key)) for key in ("logo", "logo_url", "icon", "image") if second.get(key)),
                away_logo,
            )
    return home, away, home_logo, away_logo


def _team_names(event: dict[str, Any]) -> tuple[str | None, str | None]:
    home, away, _, _ = _team_details(event)
    return home, away


_FLASHSCORE_DIV = "\u00f7"
_FLASHSCORE_SEP = "\u00ac"
_FLASHSCORE_PERIOD_BY_AC = {
    "1": "1H",
    "2": "HT",
    "12": "HT",
    "13": "2H",
    "3": "FT",
}


def parse_flashscore_board(text: str) -> list[dict[str, Any]]:
    """Decode Flashscore's global soccer board feed into compact events."""

    events: list[dict[str, Any]] = []
    for part in text.split("~"):
        if not part.startswith(f"AA{_FLASHSCORE_DIV}"):
            continue
        fields: dict[str, str] = {}
        for token in part.split(_FLASHSCORE_SEP):
            if _FLASHSCORE_DIV not in token:
                continue
            key, value = token.split(_FLASHSCORE_DIV, 1)
            fields[key] = value
        event_id = fields.get("AA")
        home = fields.get("AE") or fields.get("CX")
        away = fields.get("AF")
        if not event_id or not home or not away:
            continue
        stage = str(fields.get("AC") or "")
        status_code = str(fields.get("AB") or "")
        live_flag = fields.get("AI") == "y" or fields.get("AN") == "y"
        ended = status_code == "3" or stage == "3"
        live = not ended and (status_code == "2" or live_flag)
        home_score = fields.get("AG")
        away_score = fields.get("AH")
        score = None
        if home_score not in {None, ""} and away_score not in {None, ""}:
            score = f"{home_score}-{away_score}"
        period = "FT" if ended else _FLASHSCORE_PERIOD_BY_AC.get(stage)
        events.append(
            {
                "id": event_id,
                "home_team": home,
                "away_team": away,
                "score": score,
                "live": live,
                "ended": ended,
                "period": period,
                "status": "Full-Time" if ended else ("live" if live else "scheduled"),
                "home_logo": (
                    f"https://static.flashscore.com/res/image/data/{fields['OA']}"
                    if fields.get("OA")
                    else None
                ),
                "away_logo": (
                    f"https://static.flashscore.com/res/image/data/{fields['OB']}"
                    if fields.get("OB")
                    else None
                ),
            }
        )
    return events


def parse_flashscore_incident_score(text: str) -> dict[str, str | None]:
    """Read the current score/clock from a match-specific incident feed.

    The global Flashscore board can be served from a two-minute CDN cache.
    Match incident feeds carry per-period scores (IG/IH) and are normally
    uncached, so they are a safer fast path than trying to cache-bust the
    entire global board on every poll.
    """

    period_home = 0
    period_away = 0
    saw_period_score = False
    latest_score: str | None = None
    latest_period: str | None = None
    latest_elapsed: str | None = None
    for part in text.split("~"):
        fields: dict[str, str] = {}
        for token in part.split(_FLASHSCORE_SEP):
            if _FLASHSCORE_DIV not in token:
                continue
            key, value = token.split(_FLASHSCORE_DIV, 1)
            fields[key] = value
        if fields.get("AC"):
            latest_period = _sofascore_period(fields["AC"])
            try:
                period_home += int(fields["IG"])
                period_away += int(fields["IH"])
                saw_period_score = True
            except (KeyError, TypeError, ValueError):
                pass
        if fields.get("INX") is not None and fields.get("IOX") is not None:
            try:
                latest_score = f"{int(fields['INX'])}-{int(fields['IOX'])}"
            except (TypeError, ValueError):
                pass
        if fields.get("IB"):
            latest_elapsed = fields["IB"].strip().rstrip("'") or latest_elapsed
    if saw_period_score:
        latest_score = f"{period_home}-{period_away}"
    return {
        "score": latest_score,
        "period": latest_period,
        "elapsed": latest_elapsed,
    }


class SportradarFeed:
    """Low-latency Sportradar Soccer Push listener.

    Sportradar's Push endpoint is HTTP chunked streaming rather than a
    WebSocket.  The feed is used only for external event timing and team
    matching; Polymarket's feed/book remain authoritative for execution.
    """

    def __init__(
        self,
        *,
        api_key: str,
        push_url: str,
        schedule_url: str,
        access_level: str = "trial",
        language: str = "en",
        schedule_poll_sec: float = 30.0,
        manual_only: bool = False,
        score_fallback_enabled: bool = True,
        score_fallback_url: str = "https://site.api.espn.com/apis/site/v2/sports/soccer/all/scoreboard",
        score_fallback_poll_sec: float = 2.0,
        flashscore_enabled: bool = True,
        flashscore_url: str = "https://global.flashscore.ninja/2/x/feed/f_1_0_2_en_1",
        flashscore_fsign: str = "SW9D1eZo",
        flashscore_poll_sec: float = 1.0,
        flashscore_direct_poll_sec: float = 0.10,
    ) -> None:
        self.api_key = api_key.strip()
        self.push_url = push_url.format(access_level=access_level, language=language)
        self.schedule_url = schedule_url.format(access_level=access_level, language=language)
        self.schedule_poll_sec = max(5.0, schedule_poll_sec)
        self.manual_only = manual_only
        self.score_fallback_enabled = bool(score_fallback_enabled)
        self.score_fallback_url = score_fallback_url
        self.score_fallback_poll_sec = max(0.02, float(score_fallback_poll_sec))
        self.score_fallback_source = "espn" if "espn.com" in score_fallback_url.casefold() else "sofascore"
        self.flashscore_enabled = bool(flashscore_enabled)
        self.flashscore_url = flashscore_url
        self.flashscore_fsign = flashscore_fsign.strip() or "SW9D1eZo"
        self.flashscore_poll_sec = max(0.02, float(flashscore_poll_sec))
        self.flashscore_direct_poll_sec = max(0.10, float(flashscore_direct_poll_sec))
        self._snapshots: dict[str, SportsSnapshot] = {}
        self._fallback_snapshots: dict[str, SportsSnapshot] = {}
        self._watch_targets: dict[str, str] = {}
        self._watched_event_ids: set[str] = set()
        # Public feeds are matched to the exact Polymarket event key when a
        # board packet is ingested.  Keep that identity instead of repeating
        # fuzzy team-name matching on every strategy cycle: provider aliases
        # such as ``Dep. Pasto`` / ``AD Pasto`` and ``UNAM Pumas`` /
        # ``Pumas de la UNAM`` otherwise make a live game fall back to Gamma's
        # scoreless scheduled snapshot even though Flashscore is current.
        self._fallback_event_ids_by_target: dict[str, set[str]] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()
        self._active_event = asyncio.Event()
        self._active = False
        self._client: httpx.AsyncClient | None = None
        self._push_connected = False
        self._push_http_status: int | None = None
        self._schedule_http_status: int | None = None
        self._last_push_at = 0.0
        self._last_schedule_at = 0.0
        self._last_error: str | None = None
        self._goal_events = 0
        self._ignored_goal_events = 0
        self._buffered_goal_events = 0
        self._replayed_goal_events = 0
        self._push_goal_events = 0
        self._schedule_goal_events = 0
        self._pending_goal_events: dict[str, tuple[dict[str, Any], float]] = {}
        self._last_goal_scorer: str | None = None
        self._last_goal_at = 0.0
        self._last_goal_monotonic = 0.0
        self._last_goal_home: str | None = None
        self._last_goal_away: str | None = None
        self._last_goal_score: str | None = None
        self._last_goal_period: str | None = None
        self._fallback_http_status: int | None = None
        self._fallback_last_poll = 0.0
        self._fallback_last_error: str | None = None
        self._fallback_goal_events = 0
        self._fallback_use_curl = False
        self._flashscore_http_status: int | None = None
        self._flashscore_last_poll = 0.0
        self._flashscore_last_error: str | None = None
        self._flashscore_goal_events = 0
        self._flashscore_matched = 0
        self._flashscore_direct_http_status: int | None = None
        self._flashscore_direct_last_poll = 0.0
        self._flashscore_direct_last_error: str | None = None
        self._flashscore_direct_polls = 0
        self._last_schedule_request_monotonic = 0.0
        self._goal_signal = asyncio.Event()
        self._schedule_refresh = asyncio.Event()
        self._event_match_cache: dict[str, str] = {}
        self._close_transport_task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def start(self) -> None:
        if not self.enabled:
            return
        if not self._tasks or all(task.done() for task in self._tasks):
            self._stop.clear()
            self._tasks = [
                asyncio.create_task(self._run_push(), name="sportradar-push"),
                asyncio.create_task(self._run_schedules(), name="sportradar-schedules"),
            ]
            if self.score_fallback_enabled:
                self._tasks.append(
                    asyncio.create_task(self._run_score_fallback(), name="live-score-fallback")
                )
            if self.flashscore_enabled:
                self._tasks.append(
                    asyncio.create_task(self._run_flashscore_board(), name="flashscore-board")
                )
                self._tasks.append(
                    asyncio.create_task(
                        self._run_flashscore_incidents(),
                        name="flashscore-incidents",
                    )
                )

    def request_schedule_refresh(self) -> None:
        """Refresh team/event mapping without waiting for the normal poll."""

        self._schedule_refresh.set()

    def set_active(self, active: bool) -> None:
        """Open the external transport only after a watched match starts."""

        active = bool(active)
        if active == self._active:
            return
        self._active = active
        if active:
            self._active_event.set()
            return
        self._active_event.clear()
        self._schedule_refresh.clear()
        self._goal_signal.clear()
        self._push_connected = False
        if self._client is not None and (
            self._close_transport_task is None or self._close_transport_task.done()
        ):
            self._close_transport_task = asyncio.create_task(
                self._close_transport(),
                name="sportradar-close-idle-transport",
            )

    async def _close_transport(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def _wait_until_active(self) -> bool:
        if self._active:
            return not self._stop.is_set()
        try:
            await self._active_event.wait()
        except asyncio.CancelledError:
            raise
        return not self._stop.is_set()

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

    def set_watch_targets(self, targets: dict[str, str]) -> None:
        normalized = {str(key).casefold(): str(title) for key, title in targets.items() if key and title}
        if normalized == self._watch_targets:
            return
        self._watch_targets = normalized
        matched_ids: set[str] = set()
        for event_id, snapshot in self._snapshots.items():
            target_key = self._target_for_teams(snapshot.home_team, snapshot.away_team)
            if target_key is None:
                continue
            matched_ids.add(event_id)
            self._event_match_cache[target_key] = event_id
        self._watched_event_ids = matched_ids
        if self.manual_only:
            self._snapshots = {
                event_id: snapshot
                for event_id, snapshot in self._snapshots.items()
                if event_id in matched_ids
            }
            self._fallback_snapshots = {
                event_id: snapshot
                for event_id, snapshot in self._fallback_snapshots.items()
                if self._target_for_teams(snapshot.home_team, snapshot.away_team) is not None
            }
            self._fallback_event_ids_by_target = {
                key: {
                    event_id
                    for event_id in event_ids
                    if event_id in self._fallback_snapshots
                }
                for key, event_ids in self._fallback_event_ids_by_target.items()
                if key in normalized
            }
            self._fallback_event_ids_by_target = {
                key: event_ids
                for key, event_ids in self._fallback_event_ids_by_target.items()
                if event_ids
            }
            self._event_match_cache = {
                key: event_id
                for key, event_id in self._event_match_cache.items()
                if key in normalized and event_id in matched_ids
            }
            if not matched_ids:
                self._goal_signal.clear()
        self._schedule_refresh.set()

    def _remember_fallback_target(self, target_key: str | None, provider_id: str) -> None:
        if not target_key or not provider_id:
            return
        self._fallback_event_ids_by_target.setdefault(target_key.casefold(), set()).add(provider_id)

    def _fallback_snapshot_for(
        self,
        title: str,
        event_slug: str | None = None,
    ) -> SportsSnapshot | None:
        """Return the richest watched snapshot from the public score feed."""

        now = time.monotonic()
        direct_ids = self._fallback_event_ids_by_target.get((event_slug or "").casefold(), set())
        direct = [
            snapshot
            for event_id in direct_ids
            if (snapshot := self._fallback_snapshots.get(event_id)) is not None
            and now - snapshot.updated_at <= _snapshot_freshness_limit(snapshot)
        ]
        fuzzy = [
            snapshot
            for snapshot in self._fallback_snapshots.values()
            if now - snapshot.updated_at <= _snapshot_freshness_limit(snapshot)
            and snapshot.home_team
            and snapshot.away_team
            and _teams_match_title(snapshot.home_team, snapshot.away_team, title)
        ]
        # Preserve all providers for the event so a Flashscore score can still
        # borrow ESPN's richer clock and Gamma/Polymarket identity data.
        matched = list({id(snapshot): snapshot for snapshot in [*direct, *fuzzy]}.values())
        return _best_score_snapshot(matched, now=now)

    async def wait_for_goal(self, timeout: float) -> bool:
        """Wake the entry lane as soon as the Push stream emits a goal."""

        if self.consume_goal_signal():
            return True
        if timeout <= 0:
            return False
        try:
            await asyncio.wait_for(self._goal_signal.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        return self.consume_goal_signal()

    def consume_goal_signal(self) -> bool:
        if not self._goal_signal.is_set():
            return False
        self._goal_signal.clear()
        return True

    def goal_age_ms(self) -> float | None:
        if self._last_goal_monotonic <= 0:
            return None
        return max(0.0, (time.monotonic() - self._last_goal_monotonic) * 1000.0)

    async def stop(self) -> None:
        self._stop.set()
        self._active = False
        self._active_event.set()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._close_transport_task is not None and not self._close_transport_task.done():
            await self._close_transport_task
        self._close_transport_task = None

    def snapshot_for(
        self,
        event_slug: str,
        title: str,
        *,
        register: bool = True,
    ) -> SportsSnapshot | None:
        now = time.monotonic()
        cache_key = event_slug.casefold() or _compact(title)
        # Goal hot path must never mutate watch maps — that can force a
        # Sportradar schedule refresh mid-entry.
        if register and self.manual_only and self._watch_targets.get(cache_key) != title:
            targets = dict(self._watch_targets)
            targets[cache_key] = title
            self.set_watch_targets(targets)
        cached_event_id = self._event_match_cache.get(cache_key)
        if cached_event_id:
            cached = self._snapshots.get(cached_event_id)
            if (
                cached is not None
                and now - cached.updated_at <= _snapshot_freshness_limit(cached)
                and _teams_match_title(cached.home_team, cached.away_team, title)
            ):
                selected = _best_score_snapshot(
                    [
                        snapshot
                        for snapshot in (cached, self._fallback_snapshot_for(title, event_slug))
                        if snapshot is not None
                    ],
                    now=now,
                )
                if selected is not None:
                    return selected
            self._event_match_cache.pop(cache_key, None)

        matched = [
            (event_id, snapshot)
            for event_id, snapshot in self._snapshots.items()
            if now - snapshot.updated_at <= _snapshot_freshness_limit(snapshot)
            and snapshot.home_team
            and snapshot.away_team
            and _teams_match_title(snapshot.home_team, snapshot.away_team, title)
        ]
        if matched:
            event_id, sportradar_snapshot = max(matched, key=lambda item: item[1].updated_at)
            self._event_match_cache[cache_key] = event_id
            self._watched_event_ids.add(event_id)
        else:
            sportradar_snapshot = None
        fallback_snapshot = self._fallback_snapshot_for(title, event_slug)
        available = [snapshot for snapshot in (sportradar_snapshot, fallback_snapshot) if snapshot is not None]
        if not available:
            return None
        # A rate-limited Sportradar schedule can leave an old snapshot in the
        # cache while the public fallback already has the current score.
        return _best_score_snapshot(available, now=now)

    def health(self) -> dict[str, Any]:
        mapped_matches: list[dict[str, Any]] = []
        for event_slug, title in self._watch_targets.items():
            snapshot = self.snapshot_for(event_slug, title, register=False)
            mapped_matches.append(
                {
                    "event_slug": event_slug,
                    "home_team": snapshot.home_team if snapshot else None,
                    "away_team": snapshot.away_team if snapshot else None,
                    "score": snapshot.score if snapshot else None,
                    "period": snapshot.period if snapshot else None,
                    "live": snapshot.live if snapshot else False,
                    "ended": snapshot.ended if snapshot else False,
                    "source": snapshot.source if snapshot else None,
                    "provider_event_id": snapshot.provider_event_id if snapshot else None,
                    "direct_ids": sorted(
                        self._fallback_event_ids_by_target.get(event_slug.casefold(), set())
                    ),
                }
            )
        return {
            "enabled": self.enabled,
            "active": self._active,
            "deferred_until_start": self.enabled and not self._active,
            "push_connected": self._push_connected,
            "push_http_status": self._push_http_status,
            "schedule_http_status": self._schedule_http_status,
            "snapshots": (
                len(self._watched_event_ids)
                if self.manual_only
                else len(self._snapshots)
            ),
            "manual_only": self.manual_only,
            "watch_targets": len(self._watch_targets),
            "watched_events": len(self._watched_event_ids),
            "last_push_at": self._last_push_at or None,
            "last_schedule_at": self._last_schedule_at or None,
            "last_error": self._last_error,
            "goal_events": self._goal_events,
            "ignored_goal_events": self._ignored_goal_events,
            "buffered_goal_events": self._buffered_goal_events,
            "replayed_goal_events": self._replayed_goal_events,
            "push_goal_events": self._push_goal_events,
            "schedule_goal_events": self._schedule_goal_events,
            "pending_goal_events": len(self._pending_goal_events),
            "last_goal_scorer": self._last_goal_scorer,
            "last_goal_at": self._last_goal_at or None,
            "last_goal_home": self._last_goal_home,
            "last_goal_away": self._last_goal_away,
            "last_goal_score": self._last_goal_score,
            "last_goal_period": self._last_goal_period,
            "score_fallback_enabled": self.score_fallback_enabled,
            "score_fallback_http_status": self._fallback_http_status,
            "score_fallback_last_poll": self._fallback_last_poll or None,
            "score_fallback_snapshots": len(self._fallback_snapshots),
            "score_fallback_goal_events": self._fallback_goal_events,
            "score_fallback_error": self._fallback_last_error,
            "flashscore_enabled": self.flashscore_enabled,
            "flashscore_http_status": self._flashscore_http_status,
            "flashscore_last_poll": self._flashscore_last_poll or None,
            "flashscore_matched": self._flashscore_matched,
            "flashscore_goal_events": self._flashscore_goal_events,
            "flashscore_error": self._flashscore_last_error,
            "flashscore_direct_http_status": self._flashscore_direct_http_status,
            "flashscore_direct_last_poll": self._flashscore_direct_last_poll or None,
            "flashscore_direct_polls": self._flashscore_direct_polls,
            "flashscore_direct_poll_sec": self.flashscore_direct_poll_sec,
            "flashscore_direct_error": self._flashscore_direct_last_error,
            "mapped_matches": mapped_matches,
        }

    async def _http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=None))
        return self._client

    async def _run_schedules(self) -> None:
        retry_delay = self.schedule_poll_sec
        while not self._stop.is_set():
            if not await self._wait_until_active():
                return
            # A target update can arrive before the active gate opens.  The
            # first request already uses the latest target set, so consume
            # that stale wake-up before issuing it; otherwise the loop sends
            # a second schedule request immediately and trips trial 1 QPS.
            self._schedule_refresh.clear()
            since_last_request = time.monotonic() - self._last_schedule_request_monotonic
            if self._last_schedule_request_monotonic > 0.0 and since_last_request < 1.1:
                try:
                    await asyncio.wait_for(
                        self._stop.wait(),
                        timeout=1.1 - since_last_request,
                    )
                except asyncio.TimeoutError:
                    pass
                if self._stop.is_set():
                    return
            wait_delay = self.schedule_poll_sec
            rate_limited = False
            try:
                client = await self._http_client()
                self._last_schedule_request_monotonic = time.monotonic()
                response = await client.get(
                    self.schedule_url,
                    headers={"x-api-key": self.api_key, "accept": "application/json"},
                )
                self._schedule_http_status = response.status_code
                response.raise_for_status()
                self._merge_schedule(response.json())
                self._last_schedule_at = time.time()
                self._last_error = None
                retry_delay = self.schedule_poll_sec
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                if not self._active:
                    continue
                self._last_error = f"schedule_http_{exc.response.status_code}"
                rate_limited = exc.response.status_code == 429
                retry_after = exc.response.headers.get("retry-after")
                try:
                    requested_delay = float(retry_after) if retry_after is not None else 0.0
                except ValueError:
                    requested_delay = 0.0
                wait_delay = max(retry_delay, requested_delay)
                retry_delay = min(3600.0, max(self.schedule_poll_sec, retry_delay * 2.0))
                # A pending manual refresh cannot succeed while the endpoint
                # is rate-limited; clear it so it cannot bypass the backoff.
                self._schedule_refresh.clear()
                logger.warning(
                    "Sportradar schedule returned HTTP %s; retrying in %.1fs",
                    exc.response.status_code,
                    wait_delay,
                )
            except Exception:
                if not self._active:
                    continue
                self._last_error = "schedule_request_failed"
                logger.exception("Sportradar live schedule refresh failed")
            try:
                if rate_limited:
                    # Do not let target updates bypass a provider-mandated
                    # cooldown; they remain represented by Polymarket WS.
                    await asyncio.wait_for(self._stop.wait(), timeout=wait_delay)
                else:
                    await asyncio.wait_for(self._schedule_refresh.wait(), timeout=wait_delay)
            except asyncio.TimeoutError:
                pass
            finally:
                self._schedule_refresh.clear()

    async def _run_score_fallback(self) -> None:
        """Poll one public live-score snapshot for the manual watchlist.

        Sportradar Push carries the lowest-latency goal event, but its trial
        schedule can be rate-limited before it maps provider IDs to teams.
        The fallback is deliberately a single request for all live football,
        gated by ``set_active`` so future fixtures never consume requests.
        """

        retry_delay = self.score_fallback_poll_sec
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "en-US,en;q=0.9",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "referer": "https://www.sofascore.com/",
        }
        while not self._stop.is_set():
            if not await self._wait_until_active():
                return
            wait_delay = self.score_fallback_poll_sec
            try:
                if self._fallback_use_curl:
                    status_code, payload = await asyncio.to_thread(_curl_json, self.score_fallback_url)
                    self._fallback_http_status = status_code
                    if status_code >= 400:
                        raise RuntimeError(f"score_fallback_http_{status_code}")
                else:
                    client = await self._http_client()
                    response = await client.get(
                        self.score_fallback_url,
                        headers=headers,
                        timeout=5.0,
                    )
                    self._fallback_http_status = response.status_code
                    if response.status_code in {401, 403, 429}:
                        # Some edge networks reject httpx's TLS fingerprint
                        # while allowing curl. Switch once and keep the hot
                        # loop on the working transport thereafter.
                        self._fallback_use_curl = True
                        status_code, payload = await asyncio.to_thread(_curl_json, self.score_fallback_url)
                        self._fallback_http_status = status_code
                        if status_code >= 400:
                            raise RuntimeError(f"score_fallback_http_{status_code}")
                    else:
                        response.raise_for_status()
                        payload = response.json()
                self._merge_score_fallback(payload)
                self._fallback_last_poll = time.time()
                self._fallback_last_error = None
                retry_delay = self.score_fallback_poll_sec
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                self._fallback_last_error = f"score_fallback_http_{exc.response.status_code}"
                retry_after = exc.response.headers.get("retry-after")
                try:
                    requested_delay = float(retry_after) if retry_after is not None else 0.0
                except ValueError:
                    requested_delay = 0.0
                wait_delay = max(retry_delay, requested_delay)
                retry_delay = min(30.0, max(self.score_fallback_poll_sec, retry_delay * 2.0))
            except Exception:
                self._fallback_last_error = "score_fallback_request_failed"
                logger.debug("Public live-score fallback failed", exc_info=True)
                wait_delay = retry_delay
                retry_delay = min(30.0, max(self.score_fallback_poll_sec, retry_delay * 2.0))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait_delay)
            except asyncio.TimeoutError:
                pass

    def _known_score_for_teams(self, home: str, away: str) -> str | None:
        """Return the freshest score already known from another provider."""

        candidates = [
            snapshot
            for collection in (
                self._snapshots.values(),
                self._fallback_snapshots.values(),
            )
            for snapshot in collection
            if snapshot.home_team
            and snapshot.away_team
            and _teams_match_title(snapshot.home_team, snapshot.away_team, f"{home} vs {away}")
            and snapshot.score
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda snapshot: snapshot.updated_at).score

    def _merge_score_fallback(self, payload: Any) -> None:
        events = payload.get("events") if isinstance(payload, dict) else payload
        if not isinstance(events, list):
            return
        if any(isinstance(event, dict) and event.get("competitions") for event in events):
            events = [_normalize_espn_event(event) for event in events if isinstance(event, dict)]
        now = time.monotonic()
        for event in events:
            if not isinstance(event, dict):
                continue
            home_data = event.get("homeTeam") if isinstance(event.get("homeTeam"), dict) else {}
            away_data = event.get("awayTeam") if isinstance(event.get("awayTeam"), dict) else {}
            home = str(home_data.get("name") or home_data.get("shortName") or "") or None
            away = str(away_data.get("name") or away_data.get("shortName") or "") or None
            target_key = self._target_for_teams(home, away)
            if not home or not away or (self.manual_only and target_key is None):
                continue
            event_id = str(event.get("id") or "")
            if not event_id:
                continue
            provider_id = f"sofa:{event_id}"
            status = event.get("status") if isinstance(event.get("status"), dict) else {}
            status_type = str(status.get("type") or "").casefold()
            status_description = str(status.get("description") or "")
            period = _sofascore_period(status_description)
            ended = status_type in {
                "finished",
                "ended",
                "canceled",
                "cancelled",
                "postponed",
                "abandoned",
            } or _description_means_finished(status_description, period)
            live = not ended and status_type in {"inprogress", "live", "in_progress"}
            score = _sofascore_score(event)
            old = self._fallback_snapshots.get(provider_id)
            baseline_score = old.score if old is not None else self._known_score_for_teams(home, away)
            score_goal_team = _score_change_goal(baseline_score, score)
            rollback = _score_rolled_back(old.score if old else baseline_score, score)
            elapsed = None if ended else _sofascore_elapsed(event, period)
            period = _normalized_soccer_period(period, elapsed)
            if ended:
                period = period or "FT"
            else:
                period, elapsed = _coalesce_match_clock(period, elapsed, old)
            snapshot = SportsSnapshot(
                slug=str(event.get("slug") or "") or None,
                league="soccer",
                home_team=home,
                away_team=away,
                status=status_description or status_type,
                live=live,
                ended=ended,
                score=score,
                period=period,
                elapsed=elapsed,
                updated_at=now,
                source=self.score_fallback_source,
                provider_event_id=provider_id,
                event_type=(
                    "score_change" if score_goal_team else "score_correction" if rollback else old.event_type if old else None
                ),
                goal_team=(
                    home if score_goal_team == "home" else away if score_goal_team == "away" else None
                    if rollback else old.goal_team if old else None
                ),
                last_goal_at=(
                    now if score_goal_team else None if rollback else old.last_goal_at if old else None
                ),
                previous_score=(
                    baseline_score
                    if score_goal_team
                    else None
                    if rollback
                    else old.previous_score
                    if old
                    else None
                ),
                home_logo=None,
                away_logo=None,
            )
            self._fallback_snapshots[provider_id] = snapshot
            self._remember_fallback_target(target_key, provider_id)
            if score_goal_team and live:
                self._goal_signal.set()
                self._last_goal_monotonic = now
                self._goal_events += 1
                self._fallback_goal_events += 1
                self._last_goal_home = home
                self._last_goal_away = away
                self._last_goal_score = score
                self._last_goal_period = period
            elif rollback:
                self._goal_signal.clear()
                self._last_goal_monotonic = 0.0
                self._last_goal_home = None
                self._last_goal_away = None
                self._last_goal_score = None
                self._last_goal_period = None

    async def _run_flashscore_board(self) -> None:
        """Poll Flashscore's global soccer board as an active goal trigger."""

        retry_delay = self.flashscore_poll_sec
        headers = {
            "accept": "*/*",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "x-fsign": self.flashscore_fsign,
            "referer": "https://www.flashscore.com/",
        }
        while not self._stop.is_set():
            if not await self._wait_until_active():
                return
            wait_delay = self.flashscore_poll_sec
            try:
                client = await self._http_client()
                response = await client.get(
                    self.flashscore_url,
                    headers=headers,
                    timeout=8.0,
                )
                self._flashscore_http_status = response.status_code
                response.raise_for_status()
                self._merge_flashscore_board(response.text)
                self._flashscore_last_poll = time.time()
                self._flashscore_last_error = None
                retry_delay = self.flashscore_poll_sec
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                self._flashscore_last_error = f"flashscore_http_{exc.response.status_code}"
                wait_delay = min(30.0, max(self.flashscore_poll_sec, retry_delay))
                retry_delay = min(30.0, max(self.flashscore_poll_sec, retry_delay * 2.0))
            except Exception:
                self._flashscore_last_error = "flashscore_request_failed"
                logger.debug("Flashscore board poll failed", exc_info=True)
                wait_delay = min(30.0, max(self.flashscore_poll_sec, retry_delay))
                retry_delay = min(30.0, max(self.flashscore_poll_sec, retry_delay * 2.0))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait_delay)
            except asyncio.TimeoutError:
                pass

    async def _run_flashscore_incidents(self) -> None:
        """Poll only mapped, live manual fixtures through the uncached feed."""

        headers = {
            "accept": "*/*",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "x-fsign": self.flashscore_fsign,
            "referer": "https://www.flashscore.com/",
        }
        feed_root = self.flashscore_url.split("/x/feed/", 1)[0]
        while not self._stop.is_set():
            if not await self._wait_until_active():
                return
            event_ids = sorted(
                {
                    event_id
                    for snapshot in self._fallback_snapshots.values()
                    if snapshot.live
                    and not snapshot.ended
                    and (event_id := flashscore_event_id(snapshot.provider_event_id))
                }
            )
            if event_ids:
                client = await self._http_client()

                async def fetch(event_id: str) -> None:
                    response = await client.get(
                        f"{feed_root}/x/feed/df_sui_1_{event_id}",
                        headers=headers,
                        timeout=5.0,
                    )
                    self._flashscore_direct_http_status = response.status_code
                    response.raise_for_status()
                    self._merge_flashscore_incidents(event_id, response.text)
                    self._flashscore_direct_polls += 1

                results = await asyncio.gather(
                    *(fetch(event_id) for event_id in event_ids),
                    return_exceptions=True,
                )
                failures = [result for result in results if isinstance(result, Exception)]
                if failures:
                    self._flashscore_direct_last_error = "flashscore_direct_request_failed"
                else:
                    self._flashscore_direct_last_error = None
                self._flashscore_direct_last_poll = time.time()
            # Keep aggregate load below ~12 requests/s as the manual list grows.
            wait_delay = max(self.flashscore_direct_poll_sec, len(event_ids) / 12.0)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait_delay)
            except asyncio.TimeoutError:
                pass

    def _merge_flashscore_incidents(self, event_id: str, payload: str | bytes) -> None:
        provider_id = f"fs:{event_id}"
        old = self._fallback_snapshots.get(provider_id)
        if old is None or not old.live or old.ended:
            return
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
        parsed = parse_flashscore_incident_score(text)
        score = parsed.get("score")
        if not score:
            return
        now = time.monotonic()
        score_goal_team = _score_change_goal(old.score, score)
        rollback = _score_rolled_back(old.score, score)
        period = _normalized_soccer_period(parsed.get("period"), parsed.get("elapsed")) or old.period
        elapsed = parsed.get("elapsed") or old.elapsed
        snapshot = replace(
            old,
            score=score,
            period=period,
            elapsed=elapsed,
            updated_at=now,
            source="flashscore_direct",
            event_type=(
                "score_change"
                if score_goal_team
                else "score_correction"
                if rollback
                else old.event_type
            ),
            goal_team=(
                old.home_team
                if score_goal_team == "home"
                else old.away_team
                if score_goal_team == "away"
                else None
                if rollback
                else old.goal_team
            ),
            last_goal_at=(now if score_goal_team else None if rollback else old.last_goal_at),
            previous_score=(old.score if score_goal_team else None if rollback else old.previous_score),
        )
        self._fallback_snapshots[provider_id] = snapshot
        if score_goal_team:
            self._goal_signal.set()
            self._last_goal_monotonic = now
            self._goal_events += 1
            self._flashscore_goal_events += 1
            self._last_goal_home = snapshot.home_team
            self._last_goal_away = snapshot.away_team
            self._last_goal_score = snapshot.score
            self._last_goal_period = snapshot.period
        elif rollback:
            self._goal_signal.clear()
            self._last_goal_monotonic = 0.0
            self._last_goal_home = None
            self._last_goal_away = None
            self._last_goal_score = None
            self._last_goal_period = None

    def _merge_flashscore_board(self, payload: str | bytes) -> None:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
        events = parse_flashscore_board(text)
        now = time.monotonic()
        matched = 0
        for event in events:
            home = str(event.get("home_team") or "") or None
            away = str(event.get("away_team") or "") or None
            target_key = self._target_for_teams(home, away)
            if not home or not away or (self.manual_only and target_key is None):
                continue
            matched += 1
            event_id = str(event.get("id") or "")
            if not event_id:
                continue
            provider_id = f"fs:{event_id}"
            live = bool(event.get("live"))
            ended = bool(event.get("ended"))
            score = str(event.get("score") or "") or None
            period = str(event.get("period") or "") or None
            status = str(event.get("status") or "")
            old = self._fallback_snapshots.get(provider_id)
            # Borrow ESPN/Sofa clocks for the same fixture so Flashscore score
            # updates do not blank ``2H · 88:00`` on the operator desk.
            sibling = next(
                (
                    snapshot
                    for snapshot in self._fallback_snapshots.values()
                    if snapshot.provider_event_id != provider_id
                    and snapshot.home_team
                    and snapshot.away_team
                    and _teams_match_title(snapshot.home_team, snapshot.away_team, f"{home} vs {away}")
                ),
                None,
            )
            period, elapsed = _coalesce_match_clock(period, None, old)
            period, elapsed = _coalesce_match_clock(period, elapsed, sibling)
            baseline_score = old.score if old is not None else self._known_score_for_teams(home, away)
            score_goal_team = _score_change_goal(baseline_score, score)
            rollback = _score_rolled_back(old.score if old else baseline_score, score)
            # The aggregate board is frequently served from a ~150 second CDN
            # cache. Never let it roll back a fresher match-specific snapshot;
            # the direct incident feed itself remains responsible for VAR.
            preserve_direct = bool(
                old is not None
                and old.source == "flashscore_direct"
                and rollback
                and not ended
            )
            if preserve_direct:
                score = old.score
                rollback = False
                score_goal_team = None
            if ended:
                period = period or "FT"
            snapshot = SportsSnapshot(
                slug=None,
                league="soccer",
                home_team=home,
                away_team=away,
                status=status,
                live=live,
                ended=ended,
                score=score,
                period=period,
                elapsed=elapsed,
                updated_at=now,
                source="flashscore_direct" if preserve_direct else "flashscore",
                provider_event_id=provider_id,
                event_type=(
                    "score_change"
                    if score_goal_team
                    else "score_correction"
                    if rollback
                    else old.event_type
                    if old
                    else None
                ),
                goal_team=(
                    home
                    if score_goal_team == "home"
                    else away
                    if score_goal_team == "away"
                    else None
                    if rollback
                    else old.goal_team
                    if old
                    else None
                ),
                last_goal_at=(
                    now if score_goal_team else None if rollback else old.last_goal_at if old else None
                ),
                previous_score=(
                    baseline_score
                    if score_goal_team
                    else None
                    if rollback
                    else old.previous_score
                    if old
                    else None
                ),
                home_logo=(
                    str(event.get("home_logo") or "")
                    or (old.home_logo if old else None)
                    or (sibling.home_logo if sibling else None)
                ),
                away_logo=(
                    str(event.get("away_logo") or "")
                    or (old.away_logo if old else None)
                    or (sibling.away_logo if sibling else None)
                ),
            )
            self._fallback_snapshots[provider_id] = snapshot
            self._remember_fallback_target(target_key, provider_id)
            if score_goal_team and live:
                self._goal_signal.set()
                self._last_goal_monotonic = now
                self._goal_events += 1
                self._flashscore_goal_events += 1
                self._last_goal_home = home
                self._last_goal_away = away
                self._last_goal_score = score
                self._last_goal_period = period
            elif rollback:
                self._goal_signal.clear()
                self._last_goal_monotonic = 0.0
                self._last_goal_home = None
                self._last_goal_away = None
                self._last_goal_score = None
                self._last_goal_period = None
        self._flashscore_matched = matched

    def _merge_schedule(self, payload: Any) -> None:
        now = time.monotonic()
        for item in _schedule_items(payload):
            event = _schedule_event(item)
            event_id = event.get("id") or item.get("id")
            if not event_id:
                continue
            home, away, home_logo, away_logo = _team_details(event)
            if not home or not away:
                continue
            target_key = self._target_for_teams(home, away)
            if self.manual_only and self._watch_targets and target_key is None:
                continue
            if target_key is not None:
                self._watched_event_ids.add(str(event_id))
                self._event_match_cache[target_key] = str(event_id)
                self._replay_pending_goal(
                    str(event_id),
                    home,
                    away,
                    home_logo,
                    away_logo,
                )
            status = item.get("sport_event_status") if isinstance(item.get("sport_event_status"), dict) else {}
            live, ended = _external_status_live(status.get("status"), status.get("match_status"))
            old = self._snapshots.get(str(event_id))
            score = _external_score(status, {})
            score_goal_team = _score_change_goal(old.score if old else None, score)
            score_rollback = _score_rolled_back(old.score if old else None, score)
            goal_team = None if score_rollback else old.goal_team if old else None
            if goal_team == "home":
                goal_team = home
            elif goal_team == "away":
                goal_team = away
            elapsed = _external_elapsed(status, {})
            period = _normalized_soccer_period(
                _external_period(status.get("match_status")),
                elapsed,
            )
            period, elapsed = _coalesce_match_clock(period, elapsed, old)
            snapshot = SportsSnapshot(
                slug=None,
                league="soccer",
                home_team=home,
                away_team=away,
                status=str(status.get("status") or status.get("match_status") or ""),
                live=live,
                ended=ended,
                score=score,
                period=period,
                elapsed=elapsed,
                updated_at=now,
                source="sportradar",
                provider_event_id=str(event_id),
                event_type=(
                    "score_change"
                    if score_goal_team
                    else "score_correction"
                    if score_rollback
                    else old.event_type
                    if old
                    else None
                ),
                goal_scorer=None if score_rollback else old.goal_scorer if old else None,
                goal_team=(home if score_goal_team == "home" else away if score_goal_team == "away" else goal_team),
                last_goal_at=(
                    now
                    if score_goal_team
                    else None
                    if score_rollback
                    else old.last_goal_at
                    if old
                    else None
                ),
                previous_score=(
                    (old.score if old else None)
                    if score_goal_team
                    else None
                    if score_rollback
                    else old.previous_score
                    if old
                    else None
                ),
                home_logo=home_logo or (old.home_logo if old else None),
                away_logo=away_logo or (old.away_logo if old else None),
            )
            self._snapshots[str(event_id)] = snapshot
            watched_event = not self.manual_only or str(event_id) in self._watched_event_ids
            if score_goal_team and watched_event:
                self._goal_signal.set()
                self._last_goal_monotonic = now
                self._goal_events += 1
                self._schedule_goal_events += 1
                self._last_goal_home = home
                self._last_goal_away = away
                self._last_goal_score = score
                self._last_goal_period = snapshot.period
            elif score_rollback and watched_event:
                self._goal_signal.clear()
                self._last_goal_monotonic = 0.0
                self._last_goal_at = 0.0
                self._last_goal_home = None
                self._last_goal_away = None
                self._last_goal_score = None
                self._last_goal_period = None
            # Push can arrive a few milliseconds before the scheduled-game
            # snapshot.  Fill in the human team names as soon as the schedule
            # supplies them so team-specific totals do not miss the goal.
            if (
                watched_event
                and old
                and old.last_goal_at is not None
                and time.monotonic() - old.last_goal_at <= 60.0
            ):
                self._last_goal_home = home
                self._last_goal_away = away
                self._last_goal_score = old.score
                # A Push goal can precede the schedule/team mapping. Wake the
                # entry lane again as soon as names are available instead of
                # waiting for the next scheduled strategy pass.
                if not old.home_team or not old.away_team:
                    self._last_goal_monotonic = old.last_goal_at
                    self._goal_signal.set()

    def _replay_pending_goal(
        self,
        event_id: str,
        home: str,
        away: str,
        home_logo: str | None,
        away_logo: str | None,
    ) -> None:
        """Replay a goal that beat the manual fixture mapping response."""

        pending = self._pending_goal_events.pop(event_id, None)
        if pending is None:
            return
        payload, received_at = pending
        if time.monotonic() - received_at > 120.0:
            self._ignored_goal_events += 1
            return
        body = payload.get("payload")
        if not isinstance(body, dict):
            return
        status = body.get("sport_event_status")
        event = body.get("event")
        if not isinstance(status, dict) or not isinstance(event, dict):
            return
        score = _external_score(status, event)
        score_pair = _score_pair(score)
        competitor = str(event.get("competitor") or "").casefold()
        if score_pair is None or competitor not in {"home", "away"}:
            self._ignored_goal_events += 1
            return
        home_score, away_score = score_pair
        if competitor == "home":
            if home_score <= 0:
                return
            previous_score = f"{home_score - 1}-{away_score}"
        else:
            if away_score <= 0:
                return
            previous_score = f"{home_score}-{away_score - 1}"
        live, ended = _external_status_live(status.get("status"), status.get("match_status"))
        elapsed = _external_elapsed(status, event)
        period = _normalized_soccer_period(
            _external_period(status.get("match_status")),
            elapsed,
        )
        self._snapshots[event_id] = SportsSnapshot(
            slug=None,
            league="soccer",
            home_team=home,
            away_team=away,
            status=str(status.get("status") or status.get("match_status") or ""),
            live=live,
            ended=ended,
            score=previous_score,
            period=period,
            elapsed=elapsed,
            updated_at=max(0.0, received_at - 0.001),
            source="sportradar",
            provider_event_id=event_id,
            home_logo=home_logo,
            away_logo=away_logo,
        )
        self._process_push_payload(payload, received_at=received_at)
        self._replayed_goal_events += 1

    async def _run_push(self) -> None:
        # Trial keys allow only 1 QPS. Let the one-shot schedule/mapping call
        # start first, then open the long-lived Push stream. Starting both in
        # the same event-loop tick produced misleading 429 LimitExceeded
        # responses even when the rolling request quota was still available.
        await asyncio.sleep(1.1)
        headers = {"x-api-key": self.api_key, "accept": "application/json"}
        decoder = json.JSONDecoder()
        retry_delay = 5.0
        while not self._stop.is_set():
            if not await self._wait_until_active():
                return
            try:
                client = await self._http_client()
                async with client.stream(
                    "GET",
                    self.push_url,
                    headers=headers,
                    follow_redirects=True,
                    timeout=None,
                ) as response:
                    self._push_http_status = response.status_code
                    response.raise_for_status()
                    self._push_connected = True
                    self._last_error = None
                    retry_delay = 5.0
                    buffer = ""
                    async for chunk in response.aiter_text():
                        if self._stop.is_set():
                            return
                        buffer += chunk
                        while buffer:
                            buffer = buffer.lstrip()
                            try:
                                payload, consumed = decoder.raw_decode(buffer)
                            except json.JSONDecodeError:
                                break
                            buffer = buffer[consumed:]
                            if isinstance(payload, dict):
                                self._process_push_payload(payload)
                                self._last_push_at = time.time()
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                self._push_connected = False
                if not self._active:
                    continue
                self._last_error = f"push_http_{exc.response.status_code}"
                retry_after = exc.response.headers.get("retry-after")
                try:
                    requested_delay = float(retry_after) if retry_after is not None else 0.0
                except ValueError:
                    requested_delay = 0.0
                delay = max(retry_delay, requested_delay)
                retry_delay = min(3600.0, max(5.0, retry_delay * 3.0))
                logger.warning(
                    "Sportradar Push returned HTTP %s; retrying in %.1fs",
                    exc.response.status_code,
                    delay,
                )
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            except Exception:
                self._push_connected = False
                if not self._active:
                    continue
                self._last_error = "push_connection_failed"
                logger.exception("Sportradar Push disconnected; retrying")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass

    def _process_push_payload(
        self,
        payload: dict[str, Any],
        *,
        received_at: float | None = None,
    ) -> None:
        body = payload.get("payload")
        metadata = payload.get("metadata")
        if not isinstance(body, dict):
            return
        if not isinstance(metadata, dict):
            metadata = {}
        status = body.get("sport_event_status")
        event = body.get("event")
        if not isinstance(status, dict) or not isinstance(event, dict):
            return
        event_id = str(metadata.get("sport_event_id") or body.get("sport_event_id") or "")
        if not event_id:
            return
        event_type = str(event.get("type") or "") or None
        is_goal_event = event_type in {"score_change", "goal", "goal_scored"}
        now = received_at if received_at is not None else time.monotonic()
        if self.manual_only and event_id not in self._watched_event_ids:
            mapping_incomplete = len(self._watched_event_ids) < len(self._watch_targets)
            if is_goal_event and mapping_incomplete:
                self._pending_goal_events[event_id] = (payload, now)
                self._buffered_goal_events += 1
                # Bound global Push noise while the small manual mapping is
                # incomplete. Only an ID later matched to a manual fixture is
                # replayed; all unrelated events remain non-actionable.
                if len(self._pending_goal_events) > 128:
                    oldest = min(
                        self._pending_goal_events,
                        key=lambda key: self._pending_goal_events[key][1],
                    )
                    self._pending_goal_events.pop(oldest, None)
                    self._ignored_goal_events += 1
                self._schedule_refresh.set()
            elif is_goal_event:
                self._ignored_goal_events += 1
            return
        old = self._snapshots.get(event_id)
        score = _external_score(status, event)
        competitor = str(event.get("competitor") or "").casefold()
        score_goal_team = _score_change_goal(old.score if old else None, score)
        parsed_score = _score_pair(score)
        if (
            score_goal_team is None
            and old is None
            and is_goal_event
            and parsed_score is not None
            and (
                competitor == "home" and parsed_score[0] > 0
                or competitor == "away" and parsed_score[1] > 0
            )
        ):
            # Push can beat the first schedule snapshot. Preserve that genuine
            # goal and backfill team names as soon as the schedule arrives.
            score_goal_team = competitor
        score_rollback = _score_rolled_back(old.score if old else None, score)
        # A goal event is actionable only when the score actually increases.
        # Duplicate messages and VAR/correction updates cannot reopen the lane.
        is_goal = bool(is_goal_event and score_goal_team)
        players = event.get("players")
        scorer: str | None = None
        if isinstance(players, list):
            for player in players:
                if not isinstance(player, dict):
                    continue
                if player.get("type") in {None, "scorer"} and player.get("name"):
                    scorer = str(player["name"])
                    break
        live, ended = _external_status_live(status.get("status"), status.get("match_status"))
        goal_team = (
            old.home_team
            if score_goal_team == "home" and old and old.home_team
            else old.away_team
            if score_goal_team == "away" and old and old.away_team
            else old.home_team
            if competitor == "home" and old and old.home_team
            else old.away_team
            if competitor == "away" and old and old.away_team
            else competitor
            if competitor in {"home", "away"}
            else old.goal_team
            if old
            else None
        )
        elapsed = _external_elapsed(status, event)
        period = _normalized_soccer_period(
            _external_period(status.get("match_status")),
            elapsed,
        )
        period, elapsed = _coalesce_match_clock(period, elapsed, old)
        snapshot = SportsSnapshot(
            slug=None,
            league="soccer",
            home_team=old.home_team if old else None,
            away_team=old.away_team if old else None,
            status=str(status.get("status") or status.get("match_status") or ""),
            live=live,
            ended=ended,
            score=score,
            period=period,
            elapsed=elapsed,
            updated_at=now,
            source="sportradar",
            provider_event_id=event_id,
            event_type=event_type,
            goal_scorer=(
                scorer
                if is_goal
                else None
                if score_rollback
                else old.goal_scorer
                if old
                else None
            ),
            goal_team=None if score_rollback else goal_team if is_goal else old.goal_team if old else None,
            last_goal_at=(
                now
                if is_goal
                else None
                if score_rollback
                else old.last_goal_at
                if old
                else None
            ),
            previous_score=(
                (old.score if old else None)
                if is_goal
                else None
                if score_rollback
                else old.previous_score
                if old
                else None
            ),
            home_logo=old.home_logo if old else None,
            away_logo=old.away_logo if old else None,
        )
        self._snapshots[event_id] = snapshot
        if is_goal:
            self._goal_signal.set()
            self._last_goal_monotonic = now
            self._goal_events += 1
            self._push_goal_events += 1
            self._last_goal_scorer = scorer
            self._last_goal_at = time.time() - max(0.0, time.monotonic() - now)
            self._last_goal_home = snapshot.home_team
            self._last_goal_away = snapshot.away_team
            self._last_goal_score = snapshot.score
            self._last_goal_period = snapshot.period
            if not snapshot.home_team or not snapshot.away_team:
                self._schedule_refresh.set()
        elif score_rollback:
            self._goal_signal.clear()
            self._last_goal_monotonic = 0.0
            self._last_goal_at = 0.0
            self._last_goal_home = None
            self._last_goal_away = None
            self._last_goal_score = None
            self._last_goal_period = None
