from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

import httpx

from snipe_bot.config import Settings
from snipe_bot.clob_ws import ClobBookFeed
from snipe_bot.models import SignalRow
from snipe_bot.polymarket import MarketCandidate, MarketDiscovery, fetch_active_markets, fetch_best_asks, fetch_resolution
from snipe_bot.store import PaperStore
from snipe_bot.sports import (
    SportsFeed,
    SportsSnapshot,
    _prefer_team_name,
    _teams_from_fixture_title,
    flashscore_event_id,
    flashscore_match_url,
    is_live_and_late,
    is_snapshot_live,
    is_soccer_snapshot,
    snapshot_means_finished,
)

SKIP_REASONS = (
    "below_min_ask",
    "above_max_ask",
    "insufficient_depth",
    "deploy_cap",
    "insufficient_cash",
    "duplicate_position",
    "sports_not_watchlisted",
    "sports_not_live_late",
)

@dataclass
class CycleResult:
    considered: int = 0
    signals: int = 0
    trades: int = 0
    exits: int = 0
    clob_ws_hits: int = 0
    clob_rest_tokens: int = 0
    order_latency_ms: float = 0.0
    sports_candidates: list[dict[str, Any]] = field(default_factory=list)
    watchlist_matches: list[dict[str, Any]] = field(default_factory=list)
    watchlist_removed: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)


def _empty_skip_reasons() -> dict[str, int]:
    return {reason: 0 for reason in SKIP_REASONS}


def _record_skip(skipped_reasons: dict[str, int], reason: str) -> None:
    skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1


def _is_soccer_snapshot(snapshot: Any) -> bool:
    return isinstance(snapshot, SportsSnapshot) and is_soccer_snapshot(snapshot)


def _gamma_snapshot(candidate: MarketCandidate) -> SportsSnapshot | None:
    """Keep a watched fixture visible while the live websocket is quiet."""

    data = candidate.sports_snapshot
    if not data:
        return None
    return SportsSnapshot(
        slug=candidate.event_slug or None,
        league=str(data.get("league") or "soccer"),
        home_team=str(data["home_team"]) if data.get("home_team") else None,
        away_team=str(data["away_team"]) if data.get("away_team") else None,
        status=str(data.get("status") or ""),
        live=bool(data.get("live")),
        ended=bool(data.get("ended")),
        score=str(data["score"]) if data.get("score") is not None else None,
        period=str(data["period"]) if data.get("period") is not None else None,
        elapsed=str(data["elapsed"]) if data.get("elapsed") is not None else None,
        updated_at=time.monotonic(),
        source="gamma",
        home_logo=str(data["home_logo"]) if data.get("home_logo") else None,
        away_logo=str(data["away_logo"]) if data.get("away_logo") else None,
    )


def _candidate_field(candidate: Mapping[str, Any] | Any, name: str) -> Any:
    if isinstance(candidate, Mapping):
        return candidate.get(name)
    return getattr(candidate, name)


def size_order(
    ask: float,
    ask_size: float,
    settings: Settings,
    *,
    min_ask: float | None = None,
    max_order_usd: float | None = None,
) -> float | None:
    threshold = settings.min_ask if min_ask is None else min_ask
    if ask < threshold:
        return None

    if max_order_usd is not None:
        # A score-confirmed soccer line has its own operator-selected budget.
        # Do not silently cut it back to the conservative generic certainty
        # limits used by ordinary entries.
        max_target = max_order_usd
    else:
        max_target = min(
            settings.order_usd,
            settings.dynamic_max_order_usd,
            settings.max_loss_per_trade_usd,
        )
    if settings.dynamic_sizing and max_target > settings.min_order_usd:
        # Higher asks imply more certainty but less upside. Scale the notional
        # smoothly from $5 near 98¢ to the configured cap near 99.5¢ rather
        # than putting the same $25 at every price.
        high_price = min(0.999, threshold + 0.015)
        progress = min(1.0, max(0.0, (ask - threshold) / max(high_price - threshold, 1e-6)))
        target = settings.min_order_usd + progress * (max_target - settings.min_order_usd)
    else:
        target = max_target
    notional = min(target, ask_size * ask)
    if notional < settings.min_order_usd:
        return None
    return notional


def _compact_market_text(value: str | None) -> str:
    folded = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii").casefold()
    return re.sub(r"[^a-z0-9]", "", folded)


def _score_pair(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    match = re.search(r"(\d+)\s*[-:]\s*(\d+)", str(value))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _goal_line(title: str) -> float | None:
    match = re.search(r"\b(\d+)[.,]5\b", title)
    return float(f"{match.group(1)}.5") if match else None


def _is_supported_goal_product(
    title: str,
    outcome: str,
    home_team: str | None = None,
    away_team: str | None = None,
) -> bool:
    """Identify full-match goal books without requiring a fresh goal.

    This is used for watchlist diagnostics.  It intentionally excludes first-
    and second-half books because the strategy cannot prove those outcomes from
    the regulation score alone.
    """
    text = f"{title} {outcome}".casefold()
    if re.search(
        r"\b(?:1\s*h|2\s*h|1st\s+half|2nd\s+half|first[-\s]+half|second[-\s]+half|"
        r"primera?[-\s]+(?:mitad|parte)|segunda?[-\s]+(?:mitad|parte)|"
        r"primer[-\s]+tiempo|segundo[-\s]+tiempo)\b",
        text,
    ):
        return False
    return _goal_line(text) is not None and _full_match_total_label(
        title,
        home_team,
        away_team,
    ) and any(
        marker in text
        for marker in (
            "total goals",
            "match total",
            "game total",
            "totals",
            "totales",
            "o/u",
            "over/under",
        )
    )


def _team_name_matches(left: str | None, right: str | None) -> bool:
    left_compact = _compact_market_text(left)
    right_compact = _compact_market_text(right)
    if not left_compact or not right_compact:
        return False
    if left_compact in right_compact or right_compact in left_compact:
        return True
    left_folded = unicodedata.normalize("NFKD", left or "").encode("ascii", "ignore").decode("ascii").casefold()
    right_folded = unicodedata.normalize("NFKD", right or "").encode("ascii", "ignore").decode("ascii").casefold()
    left_tokens = {token for token in re.findall(r"[a-z0-9]+", left_folded) if len(token) >= 4}
    right_tokens = {token for token in re.findall(r"[a-z0-9]+", right_folded) if len(token) >= 4}
    return bool(left_tokens & right_tokens)


def _full_match_total_label(
    title: str,
    home_team: str | None = None,
    away_team: str | None = None,
) -> bool:
    """Accept only the regulation-time aggregate O/U book.

    Team totals, BTTS and first-team-to-score are deliberately excluded.  A
    goal (or a VAR correction) can therefore unlock only one aggregate line.
    """
    market_label = re.split(r"[—–]", title)[-1]
    market_detail = market_label.rsplit(":", 1)[-1].strip()
    detail = market_detail.casefold()
    if any(
        marker in detail
        for marker in (
            "team total",
            "team goals",
            "both teams to score",
            "ambos equipos",
            "first team to score",
            "primer equipo",
        )
    ):
        return False
    if _team_name_matches(home_team, market_detail) or _team_name_matches(away_team, market_detail):
        return False
    return bool(
        re.match(
            r"^(?:o/u\b|over/under\b|totals?\b|totales?\b|"
            r"total\s+(?:goals?|de\s+goles)\b|match\s+totals?\b|"
            r"game\s+totals?\b|total\s+del\s+partido\b)",
            detail,
        )
    )


def _is_non_regulation_period(period: str | None) -> bool:
    key = _compact_market_text(period)
    return key in {
        "aet",
        "et",
        "extratime",
        "overtime",
        "penalties",
        "penaltyshootout",
        "shootout",
    }


def _is_goal_market(
    title: str,
    outcome: str,
    goal_team: str | None,
    period: str | None = None,
    score: str | None = None,
    home_team: str | None = None,
    away_team: str | None = None,
    previous_score: str | None = None,
) -> bool:
    """Return whether this goal just locked the soccer outcome.

    Only newly locked lines are eligible. Arming every already-certain Over
    (for example Over 1.5 after a late 4th goal) fills leftover 100¢ asks with
    no edge. A multi-goal jump still arms every line the jump newly proves.
    """
    text = f"{title} {outcome}".casefold()
    compact_outcome = _compact_market_text(outcome)
    # Polymarket soccer totals settle on regulation time. A score change in
    # extra time or a shootout cannot lock the full-match total, even when the
    # provider's live scoreboard includes that goal in the displayed score.
    if _is_non_regulation_period(period):
        return False
    parsed_score = _score_pair(score)
    previous_pair = _score_pair(previous_score)
    total_goals = sum(parsed_score) if parsed_score else None
    previous_total = sum(previous_pair) if previous_pair else None
    first_team_to_score = bool(
        "first team to score" in text
        or "primer equipo en marcar" in text
        or re.search(r"\bto\s+score\s+first\b", text)
        or re.search(r"\bmarcar\s+primero\b", text)
    )
    first_half = bool(
        re.search(
            r"\b(?:1\s*h|1st\s+half|first[-\s]+half|primera?[-\s]+(?:mitad|parte)|primer[-\s]+tiempo)\b",
            text,
        )
    )
    second_half = bool(
        re.search(
            r"\b(?:2\s*h|2nd\s+half|second[-\s]+half|segunda?[-\s]+(?:mitad|parte)|segundo[-\s]+tiempo)\b",
            text,
        )
    )
    # Per-half scores are not consistently present in the live feed. Using
    # the full-match score for 1H/2H totals can turn an unproven leg into a
    # supposed certainty, so the goal strategy uses regulation markets only.
    if first_half or second_half:
        return False

    if not first_team_to_score and any(
        marker in text
        for marker in ("player to score", "anytime scorer", "top scorer", "goleador", "jugador en marcar")
    ):
        return False

    if first_team_to_score:
        return False

    btts_market = bool(
        "both teams to score" in text
        or "ambos equipos en marcar" in text
        or "ambos equipos marcan" in text
    )
    if btts_market:
        return False

    line = _goal_line(text)
    if line is None:
        return False
    if not _full_match_total_label(title, home_team, away_team):
        return False
    over_word = bool(
        re.search(r"\bover\b", text)
        or re.search(r"\b(?:more|mas|m[aá]s)\b", text)
    )
    totals_label = any(
        term in text
        for term in (
            "total goals",
            "match total",
            "game total",
            "totals",
            "totales",
            "partido",
            "o/u",
            "over/under",
        )
    )
    over_leg = compact_outcome in {"yes", "si", "sí", "over", "mas", "more", "más"} or over_word
    under_leg = compact_outcome in {"no", "under", "less", "menos"}
    if under_leg or not (over_leg and (totals_label or first_half or second_half)):
        return False
    if parsed_score is None:
        # Backwards-compatible helper behavior when no score is available.
        return line == 0.5
    if total_goals is None:
        return False

    def _newly_locked(current_goals: int, prior_goals: int | None) -> bool:
        locked_now = 0.5 <= line <= current_goals - 0.5
        if not locked_now:
            return False
        if prior_goals is None:
            return line == current_goals - 0.5
        return not (0.5 <= line <= prior_goals - 0.5)

    return _newly_locked(total_goals, previous_total)


def _is_next_goal_market(candidate: MarketCandidate, snapshot: Any) -> bool:
    """Return whether either possible next goal could guarantee this leg.

    Only these books need to stay hot before a goal. Subscribing every child
    market of every watched match produced hundreds of noisy websocket books
    and could starve the actual goal callback on a small VPS.
    """

    if not _is_soccer_snapshot(snapshot):
        return False
    parsed_score = _score_pair(getattr(snapshot, "score", None))
    home_team = getattr(snapshot, "home_team", None)
    away_team = getattr(snapshot, "away_team", None)
    if parsed_score is None or not home_team or not away_team:
        return False
    home_goals, away_goals = parsed_score
    possible_goals = (
        (home_team, f"{home_goals + 1}-{away_goals}"),
        (away_team, f"{home_goals}-{away_goals + 1}"),
    )
    return any(
        _is_goal_market(
            candidate.title,
            candidate.outcome,
            goal_team,
            getattr(snapshot, "period", None),
            resulting_score,
            home_team,
            away_team,
            previous_score=f"{home_goals}-{away_goals}",
        )
        for goal_team, resulting_score in possible_goals
    )


def run_entries(
    store: PaperStore,
    settings: Settings,
    candidates_with_asks: list[Mapping[str, Any] | Any],
    *,
    ts: int | None = None,
) -> CycleResult:
    now = ts if ts is not None else int(time.time())
    result = CycleResult(skipped_reasons=_empty_skip_reasons())

    for candidate in candidates_with_asks:
        result.considered += 1
        ask = float(_candidate_field(candidate, "ask"))
        ask_size = float(_candidate_field(candidate, "ask_size"))

        category = str(_candidate_field(candidate, "category"))
        goal_entry = category == "sports" and bool(_candidate_field(candidate, "sports_goal_entry"))
        entry_min_ask = settings.sports_goal_min_ask if goal_entry else settings.min_ask
        entry_max_ask = settings.sports_goal_max_ask if goal_entry else None

        if ask < entry_min_ask:
            _record_skip(result.skipped_reasons, "below_min_ask")
            continue
        if entry_max_ask is not None and ask > entry_max_ask:
            _record_skip(result.skipped_reasons, "above_max_ask")
            continue

        notional = size_order(
            ask,
            ask_size,
            settings,
            min_ask=entry_min_ask,
            max_order_usd=settings.sports_goal_max_order_usd if goal_entry else None,
        )
        if notional is None:
            _record_skip(result.skipped_reasons, "insufficient_depth")
            continue

        result.signals += 1

        market_id = str(_candidate_field(candidate, "market_id"))
        outcome = str(_candidate_field(candidate, "outcome"))
        title = str(_candidate_field(candidate, "title"))
        skip_reason: str | None = None
        if (market_id, outcome) in store.positions and store.positions[(market_id, outcome)].status == "open":
            skip_reason = "duplicate_position"
        elif store.deployed_usd() + notional > settings.max_deploy_usd:
            skip_reason = "deploy_cap"
        elif store.equity_metrics()["cash_available"] < notional:
            skip_reason = "insufficient_cash"

        store.record_signal(
            SignalRow(
                market_id=market_id,
                title=title,
                outcome=outcome,
                category=category,
                ask=ask,
                size_usd=notional,
                qualified=skip_reason is None,
                ts=now,
            )
        )

        if skip_reason is not None:
            _record_skip(result.skipped_reasons, skip_reason)
            continue

        store.record_buy(
            market_id=market_id,
            token_id=str(_candidate_field(candidate, "token_id")),
            outcome=outcome,
            title=title,
            category=category,
            price=ask,
            notional_usd=notional,
            ts=now,
            event_slug=str(_candidate_field(candidate, "event_slug")) if _candidate_field(candidate, "event_slug") else None,
            fee_usd=_taker_fee_usd(candidate, ask, notional, settings),
        )
        result.trades += 1

    return result


def _taker_fee_usd(
    candidate: Mapping[str, Any] | Any,
    price: float,
    notional_usd: float,
    settings: Settings,
) -> float | None:
    """Apply CLOB V2's price-dependent taker curve when fees are enabled."""

    if not bool(_candidate_field(candidate, "fees_enabled")):
        return None
    category = str(_candidate_field(candidate, "category"))
    try:
        discovered_rate = float(_candidate_field(candidate, "taker_fee_rate") or 0.0)
    except (TypeError, ValueError):
        discovered_rate = 0.0
    rate = discovered_rate or (
        settings.sports_taker_fee_rate
        if category == "sports"
        else 0.0
    )
    if rate <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0.0
    shares = notional_usd / price
    return round(shares * rate * price * (1.0 - price), 5)


async def run_redeems(
    store: PaperStore,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    ts: int | None = None,
    retry_state: dict[str, tuple[int, float]] | None = None,
) -> int:
    now = ts if ts is not None else int(time.time())
    exits = 0

    retry_now = time.monotonic()
    positions = [
        position
        for position in store.open_positions()
        if retry_state is None
        or retry_state.get(position.market_id, (0, 0.0))[1] <= retry_now
    ]
    if not positions:
        return 0

    async def resolve(position: Any) -> dict[str, Any] | None:
        try:
            return await fetch_resolution(
                client,
                position.market_id,
                settings,
                event_slug=position.event_slug,
                title=position.title,
                opened_ts=position.opened_ts,
            )
        except Exception:
            # One Gamma timeout must not block redeems for every other
            # position. The next cycle retries the failed market.
            return None

    resolutions = await asyncio.gather(*(resolve(position) for position in positions))
    for position, resolution in zip(positions, resolutions):
        discovered_event_slug = resolution.get("event_slug") if resolution else None
        if discovered_event_slug and not position.event_slug:
            position.event_slug = str(discovered_event_slug)
            store.save()
        if resolution is None or not resolution.get("closed"):
            if retry_state is not None:
                attempts = retry_state.get(position.market_id, (0, 0.0))[0] + 1
                # Check immediately after entry, then ease unresolved Gamma
                # rows to a five-second cadence so settlement cannot starve
                # the goal-to-order path.
                # Once a market has remained unresolved for many cycles the
                # exponent can grow past the floating-point range before
                # ``min`` gets a chance to cap it.  Three doublings already
                # exceed the five-second ceiling, so cap the exponent first.
                exponent = min(3, max(0, attempts - 1))
                delay = min(5.0, 2.0 ** exponent)
                retry_state[position.market_id] = (attempts, retry_now + delay)
            continue

        if retry_state is not None:
            retry_state.pop(position.market_id, None)

        payouts = resolution.get("payouts", {})
        payout = float(payouts.get(position.outcome, 0.0))
        store.record_redeem(
            market_id=position.market_id,
            outcome=position.outcome,
            payout=payout,
            ts=now,
        )
        exits += 1

    return exits


async def _hunt_goal_asks(
    client: httpx.AsyncClient,
    token_ids: list[str],
    clob_feed: ClobBookFeed | None,
    settings: Settings,
    *,
    budget_ms: float,
    min_ask: float,
    max_ask: float | None = None,
) -> dict[str, tuple[float | None, float]]:
    """Probe WS+REST until each token has a fillable ask or the budget expires.

    Take the first ask in ``[min_ask, max_ask]`` and stop for that token —
    continuing to poll only lets the book reprice toward 100¢ before we fill.
    """

    refreshed: dict[str, tuple[float | None, float]] = {}
    if not token_ids:
        return refreshed
    pending = set(token_ids)
    deadline = time.perf_counter() + max(0.0, budget_ms) / 1000.0
    ceiling = max_ask if max_ask is not None else float("inf")

    def _usable(ask: float) -> bool:
        return min_ask <= ask <= ceiling

    def _absorb(batch: dict[str, tuple[float | None, float]]) -> None:
        for token_id, quote in batch.items():
            ask, size = quote
            if ask is None or ask <= 0:
                continue
            previous = refreshed.get(token_id)
            # Keep the earliest usable quote; never replace a fillable ask with
            # a later, usually higher certainty print.
            if previous and previous[0] is not None and _usable(previous[0]):
                continue
            if previous and previous[0] is not None and ask > previous[0] and previous[0] > 0:
                # Prefer the cheaper print when both are below the floor.
                if ask < min_ask:
                    refreshed[token_id] = previous
                    continue
            if ask > ceiling:
                # Residual 99–100¢ books are not a snipe — keep hunting for a
                # cheaper print while budget remains.
                continue
            refreshed[token_id] = (float(ask), float(size))
            if _usable(float(ask)):
                pending.discard(token_id)

    while pending:
        # First pass: hit WS and REST together so we do not serialize RTT.
        rest_task = asyncio.create_task(fetch_best_asks(client, list(pending), settings))
        if clob_feed is not None:
            _absorb(clob_feed.get_many(list(pending), max_age_seconds=0.0))
        if pending:
            _absorb(await rest_task)
        else:
            rest_task.cancel()
            try:
                await rest_task
            except asyncio.CancelledError:
                pass
        if not pending or time.perf_counter() >= deadline:
            break
        # No sleep — burn the remaining budget on immediate retries.
    return refreshed


async def run_cycle(
    store: PaperStore,
    settings: Settings,
    client: httpx.AsyncClient,
    sports_feed: SportsFeed | None = None,
    market_discovery: MarketDiscovery | None = None,
    clob_feed: ClobBookFeed | None = None,
    check_redeems: bool = True,
    *,
    entry_latency_ms: float = 0.0,
    goal_fast_lane: bool = False,
) -> CycleResult:
    exits = await run_redeems(store, settings, client) if check_redeems else 0

    if store.status != "running":
        return CycleResult(exits=exits, skipped_reasons=_empty_skip_reasons())

    candidates = (
        await market_discovery.fetch(client, settings)
        if market_discovery is not None
        else await fetch_active_markets(client, settings)
    )
    now = datetime.now(UTC)
    eligible_candidates: list[MarketCandidate] = []
    subscription_token_ids: list[str] = []
    temporal_skips = {reason: 0 for reason in SKIP_REASONS}
    # Gamma exposes many child markets for the same match (Totals, team
    # totals, halves, etc.).  Resolve Sportradar once per event instead of
    # scanning the feed for every outcome; this keeps /api/state responsive
    # even when several thousand soccer outcomes are active.
    sports_representatives: dict[str, MarketCandidate] = {}
    for candidate in candidates:
        if candidate.category != "sports":
            continue
        if settings.sports_manual_only and not candidate.watchlist_ids:
            continue
        event_key = candidate.event_slug or candidate.title
        current = sports_representatives.get(event_key)
        if current is None or len(candidate.title) > len(current.title):
            sports_representatives[event_key] = candidate
    sports_snapshot_cache: dict[str, tuple[Any, bool, bool]] = {}
    if sports_feed is not None:
        all_watch_targets = {
            key: candidate.title for key, candidate in sports_representatives.items()
        }
        # Goal hot path must not spend time rewriting feed target maps.
        if not goal_fast_lane:
            set_watch_targets = getattr(sports_feed, "set_watch_targets", None)
            if callable(set_watch_targets):
                set_watch_targets(all_watch_targets)
        # Keep the operator's local Polymarket fallback warm for every
        # watched fixture, but do not wake Sportradar until Polymarket's
        # scheduled start has arrived. This is the boundary that prevents
        # future fixtures from consuming the external API quota.
        external_targets = {
            key: candidate.title
            for key, candidate in sports_representatives.items()
            if (
                candidate.start_time is None
                or candidate.start_time.timestamp()
                <= now.timestamp() + settings.sports_external_start_lead_seconds
                or bool((candidate.sports_snapshot or {}).get("live"))
            )
        }
        for event_key, representative in sports_representatives.items():
            gamma_snapshot = _gamma_snapshot(representative)
            seed_snapshot = getattr(sports_feed, "seed_snapshot", None)
            if gamma_snapshot is not None and callable(seed_snapshot) and not goal_fast_lane:
                seed_snapshot(gamma_snapshot)
            snapshot_for = getattr(sports_feed, "snapshot_for", None)
            if callable(snapshot_for):
                try:
                    snapshot = snapshot_for(
                        event_key,
                        representative.title,
                        track_external=not goal_fast_lane,
                    )
                except TypeError:
                    # Older feed stubs in tests may only accept slug + title.
                    snapshot = snapshot_for(event_key, representative.title)
            else:
                snapshot = None
            if snapshot is None:
                snapshot = gamma_snapshot
            live = bool(snapshot and is_snapshot_live(snapshot))
            eligible = bool(
                live
                and snapshot
                and is_live_and_late(snapshot, goal_window_seconds=settings.sports_goal_window_seconds)
            )
            sports_snapshot_cache[event_key] = (snapshot, live, eligible)
            # Polymarket's live flag is the execution clock. It can move a
            # fixture into play before Gamma's scheduled timestamp, so wake
            # the external feed immediately when the local sports WebSocket
            # observes that transition.
            if live:
                external_targets[event_key] = representative.title
        if not goal_fast_lane:
            set_external_targets = getattr(sports_feed, "set_external_watch_targets", None)
            if callable(set_external_targets):
                set_external_targets(external_targets)
        # Keep Flashscore/ESPN polling even on goal cycles. Previously only
        # scheduled passes called set_external_active, so the first live goal
        # could arrive while the external board was still asleep.
        set_external_active = getattr(sports_feed, "set_external_active", None)
        if callable(set_external_active):
            set_external_active(bool(external_targets))
    # Keep the operator-facing watchlist independent from the low-latency
    # execution lane.  A goal-triggered pass intentionally narrows
    # ``candidates`` to one or two fixtures, but that must not make every
    # other manually watched match disappear from the dashboard.
    watchlist_candidates = candidates
    active_goal_events: set[str] = set()
    if goal_fast_lane:
        # The Push-triggered lane has one job: process only events with a
        # fresh score change. Unrelated fixtures remain cached and resume on
        # the next normal pass.
        goal_now = time.monotonic()
        active_goal_events = {
            event_key
            for event_key, (snapshot, live, _) in sports_snapshot_cache.items()
            if live
            and snapshot is not None
            and snapshot.last_goal_at is not None
            and goal_now - snapshot.last_goal_at <= settings.sports_goal_window_seconds
            and snapshot.goal_team
            and _score_pair(snapshot.score) is not None
        }
        candidates = [
            candidate
            for candidate in candidates
            if candidate.category == "sports"
            and (candidate.event_slug or candidate.title) in active_goal_events
        ]
    watchlist_matches: list[dict[str, Any]] = []
    watched_events: dict[str, list[MarketCandidate]] = {}
    for candidate in watchlist_candidates:
        if candidate.category == "sports" and candidate.watchlist_ids:
            event_key = candidate.event_slug or candidate.title
            # Goal wakes only render the scoring fixture. Other desks rebuild
            # on the next scheduled pass so this cycle can hunt asks sooner.
            if goal_fast_lane and event_key not in active_goal_events:
                continue
            watched_events.setdefault(event_key, []).append(candidate)
    for event_key, watched_candidates in watched_events.items():
        snapshot, live, eligible = sports_snapshot_cache.get(event_key, (None, False, False))
        if snapshot is None:
            continue
        representative = max(watched_candidates, key=lambda item: len(item.title))
        goal_recent = bool(
            snapshot.last_goal_at is not None
            and time.monotonic() - snapshot.last_goal_at <= settings.sports_goal_window_seconds
        )
        goal_age_seconds = (
            time.monotonic() - snapshot.last_goal_at
            if snapshot.last_goal_at is not None
            else None
        )
        observed_goal = bool(goal_recent and snapshot.goal_team and _score_pair(snapshot.score) is not None)
        confirmed_goal = bool(
            observed_goal
            and goal_age_seconds is not None
            and goal_age_seconds >= settings.sports_goal_confirmation_seconds
        )
        goal_market_count = (
            sum(
                1
                for item in watched_candidates
                if _is_goal_market(
                    item.title,
                    item.outcome,
                    snapshot.goal_team,
                    snapshot.period,
                    snapshot.score,
                    snapshot.home_team,
                    snapshot.away_team,
                    getattr(snapshot, "previous_score", None),
                )
            )
            if confirmed_goal
            else 0
        )
        published_goal_market_count = sum(
            1
            for item in watched_candidates
            if _is_supported_goal_product(
                item.title,
                item.outcome,
                snapshot.home_team,
                snapshot.away_team,
            )
        )
        soccer_goal_only = settings.sports_soccer_goal_only and _is_soccer_snapshot(snapshot)
        ended = snapshot_means_finished(snapshot)
        match_live = bool(live and not ended)
        starts_at = representative.start_time
        # Sportradar/ESPN drop FT fixtures while Gamma keeps the event open.
        # Without this, the desk shows "POR INICIAR / Fuera de vivo" for hours.
        if (
            not ended
            and not match_live
            and starts_at is not None
            and starts_at <= now - timedelta(hours=2, minutes=30)
        ):
            ended = True
        ready = bool(match_live and eligible and (confirmed_goal if soccer_goal_only else True))
        scheduled_wait = bool(starts_at is not None and starts_at > now and not match_live and not ended)
        if ended:
            entry_block_reason = "partido finalizado"
        elif scheduled_wait:
            entry_block_reason = "esperando inicio en Polymarket"
        elif not match_live:
            entry_block_reason = "partido no live"
        elif observed_goal and not confirmed_goal:
            entry_block_reason = "confirmando marcador"
        elif observed_goal and _is_non_regulation_period(snapshot.period):
            entry_block_reason = "gol fuera de tiempo reglamentario"
        elif published_goal_market_count == 0:
            entry_block_reason = "sin mercados de goles en Polymarket"
        elif not observed_goal:
            # No recent score change means the match is idle, not stuck in
            # the short provisional-goal confirmation guard.
            entry_block_reason = "esperando próximo gol"
        elif goal_market_count == 0:
            entry_block_reason = "sin línea garantizada"
        elif not ready:
            entry_block_reason = "sin línea garantizada"
        else:
            entry_block_reason = None
        title_home, title_away = _teams_from_fixture_title(representative.title)
        home_team = _prefer_team_name(title_home, snapshot.home_team)
        away_team = _prefer_team_name(title_away, snapshot.away_team)
        watchlist_matches.append(
            {
                "watchlist_ids": sorted({item_id for item in watched_candidates for item_id in item.watchlist_ids}),
                "event_slug": event_key,
                "title": representative.title,
                "home_team": home_team or snapshot.home_team,
                "away_team": away_team or snapshot.away_team,
                "home_logo": snapshot.home_logo,
                "away_logo": snapshot.away_logo,
                "score": snapshot.score,
                "period": "FT" if ended else snapshot.period,
                "elapsed": None if ended else snapshot.elapsed,
                "live": match_live,
                "analyzing": match_live,
                "goal_market_count": goal_market_count,
                "published_goal_market_count": published_goal_market_count,
                "entry_block_reason": entry_block_reason,
                "ended": ended,
                "goal_scorer": snapshot.goal_scorer,
                "goal_team": snapshot.goal_team,
                "last_goal_at": (
                    round(time.time() - goal_age_seconds)
                    if goal_age_seconds is not None
                    else None
                ),
                "goal_recent": goal_recent,
                "goal_confirmation_pending": bool(observed_goal and not confirmed_goal),
                "ready": ready,
                "source": snapshot.source,
                "flashscore_match_id": flashscore_event_id(snapshot.provider_event_id),
                "flashscore_url": flashscore_match_url(snapshot.provider_event_id),
                "start_time": starts_at.isoformat() if starts_at is not None else None,
                "seconds_to_start": (
                    max(0, int((starts_at - now).total_seconds()))
                    if starts_at is not None and starts_at > now
                    else 0
                    if starts_at is not None
                    else None
                ),
                "external_active": bool(
                    starts_at is None
                    or starts_at.timestamp() <= now.timestamp() + settings.sports_external_start_lead_seconds
                    or bool((representative.sports_snapshot or {}).get("live"))
                ),
            }
        )
    for candidate in candidates:
        if candidate.category == "sports":
            if settings.sports_manual_only and not candidate.watchlist_ids:
                _record_skip(temporal_skips, "sports_not_watchlisted")
                continue
            event_key = candidate.event_slug or candidate.title
            cached_snapshot = sports_snapshot_cache.get(event_key)
            # Scheduled games remain only in the operator's list. Once live,
            # warm every selected market before a goal so the goal-to-order
            # path stays entirely in memory.
            if cached_snapshot is None or not cached_snapshot[1]:
                _record_skip(temporal_skips, "sports_not_live_late")
                continue
            snapshot = cached_snapshot[0]
            goal_recent = bool(
                snapshot.last_goal_at is not None
                and time.monotonic() - snapshot.last_goal_at <= settings.sports_goal_window_seconds
            )
            goal_age_seconds = (
                time.monotonic() - snapshot.last_goal_at
                if snapshot.last_goal_at is not None
                else None
            )
            observed_goal = bool(
                goal_recent
                and snapshot.goal_team
                and _score_pair(snapshot.score) is not None
            )
            confirmed_goal = bool(
                observed_goal
                and goal_age_seconds is not None
                and goal_age_seconds >= settings.sports_goal_confirmation_seconds
            )
            observed_goal_market = bool(
                observed_goal
                and _is_goal_market(
                    candidate.title,
                    candidate.outcome,
                    snapshot.goal_team,
                    snapshot.period,
                    snapshot.score,
                    snapshot.home_team,
                    snapshot.away_team,
                    getattr(snapshot, "previous_score", None),
                )
            )
            current_goal_market = bool(confirmed_goal and observed_goal_market)
            soccer_goal_only = settings.sports_soccer_goal_only and _is_soccer_snapshot(snapshot)
            # Before a goal, keep only the exact lines that either team's next
            # goal can lock. Once confirmed, retain only the legs made true by
            # that score change.
            if observed_goal_market or (not observed_goal and _is_next_goal_market(candidate, snapshot)):
                subscription_token_ids.append(candidate.token_id)
            if soccer_goal_only:
                if not current_goal_market:
                    _record_skip(temporal_skips, "sports_not_live_late")
                    continue
            else:
                if not cached_snapshot[2]:
                    _record_skip(temporal_skips, "sports_not_live_late")
                    continue
                if goal_recent and not current_goal_market:
                    _record_skip(temporal_skips, "sports_not_live_late")
                    continue
                if not goal_recent:
                    subscription_token_ids.append(candidate.token_id)
        eligible_candidates.append(candidate)

    candidates_with_asks: list[dict[str, Any]] = []
    sports_candidates: list[dict[str, Any]] = []
    eligible_token_ids = [candidate.token_id for candidate in eligible_candidates]
    asks_by_token: dict[str, tuple[float | None, float]] = {}
    if clob_feed is not None:
        # Subscribing both outcomes also makes the balanced-market guard an
        # in-memory comparison. The first cycle after discovery intentionally
        # falls back to REST while the initial book snapshot arrives.
        add_tokens = getattr(clob_feed, "add_tokens", None)
        if goal_fast_lane and callable(add_tokens):
            # Do not unsubscribe the books warmed for other watched games
            # while handling this match's urgent score change.
            add_tokens(subscription_token_ids)
        else:
            clob_feed.set_tokens(subscription_token_ids)
    # On the goal hot path, fire REST beside the WS read so empty books do not
    # add a full extra round-trip after the websocket miss.
    rest_ask_task: asyncio.Task[dict[str, tuple[float | None, float]]] | None = None
    if eligible_token_ids and goal_fast_lane:
        rest_ask_task = asyncio.create_task(fetch_best_asks(client, eligible_token_ids, settings))
    if clob_feed is not None:
        asks_by_token.update(
            clob_feed.get_many(eligible_token_ids, max_age_seconds=settings.clob_ws_max_age_sec)
        )
    clob_ws_hits = len(asks_by_token)
    missing_token_ids: list[str] = []
    if rest_ask_task is not None:
        # A fresh websocket book is already the fastest executable view. Do
        # not wait for the parallel REST fallback when every urgent token has
        # a positive quote; cancelling it removes one CLOB RTT from fills.
        ws_complete = bool(eligible_token_ids) and all(
            token_id in asks_by_token
            and asks_by_token[token_id][0] is not None
            and float(asks_by_token[token_id][0] or 0.0) > 0.0
            and float(asks_by_token[token_id][1] or 0.0) > 0.0
            for token_id in eligible_token_ids
        )
        if ws_complete:
            rest_ask_task.cancel()
            await asyncio.gather(rest_ask_task, return_exceptions=True)
        else:
            rest_asks = await rest_ask_task
            for token_id, quote in rest_asks.items():
                current = asks_by_token.get(token_id)
                if current is None or current[0] in {None, 0.0}:
                    asks_by_token[token_id] = quote
                    missing_token_ids.append(token_id)
    else:
        missing_token_ids = [token_id for token_id in eligible_token_ids if token_id not in asks_by_token]
        if missing_token_ids:
            asks_by_token.update(await fetch_best_asks(client, missing_token_ids, settings))
    for candidate in eligible_candidates:
        ask, ask_size = asks_by_token.get(candidate.token_id, (None, 0.0))
        sports_goal_entry = False
        if candidate.category == "sports":
            event_key = candidate.event_slug or candidate.title
            snapshot = sports_snapshot_cache.get(event_key, (None, False, False))[0]
            goal_recent = bool(
                snapshot
                and snapshot.last_goal_at is not None
                and time.monotonic() - snapshot.last_goal_at <= settings.sports_goal_window_seconds
            )
            goal_market = bool(
                snapshot
                and _is_goal_market(
                    candidate.title,
                    candidate.outcome,
                    snapshot.goal_team,
                    snapshot.period,
                    snapshot.score,
                    snapshot.home_team,
                    snapshot.away_team,
                    getattr(snapshot, "previous_score", None),
                )
            )
            sports_goal_entry = goal_recent and goal_market
            # Goal lanes must stay in the hunt even when the book is temporarily
            # blank — skipping here forced a later fill once ask reopened at 100¢.
            if ask is None and not sports_goal_entry:
                continue
            sports_candidates.append(
                {
                    "market_id": candidate.condition_id,
                    "event_slug": candidate.event_slug,
                    "title": candidate.title,
                    "outcome": candidate.outcome,
                    "ask": float(ask or 0.0),
                    "ask_size": float(ask_size or 0.0),
                    "size_usd": (
                        size_order(
                            float(ask or 0.0),
                            float(ask_size or 0.0),
                            settings,
                            min_ask=settings.sports_goal_min_ask if sports_goal_entry else None,
                            max_order_usd=settings.sports_goal_max_order_usd if sports_goal_entry else None,
                        )
                        or 0.0
                    ),
                    "score": snapshot.score if snapshot else None,
                    "period": snapshot.period if snapshot else None,
                    "elapsed": snapshot.elapsed if snapshot else None,
                    "goal_scorer": snapshot.goal_scorer if snapshot else None,
                    "goal_team": snapshot.goal_team if snapshot else None,
                    "goal_recent": goal_recent,
                    "source": snapshot.source if snapshot else None,
                    "sports_goal_entry": sports_goal_entry,
                    "decision": "candidato",
                }
            )
        elif ask is None:
            continue
        candidates_with_asks.append(
            {
                "market_id": candidate.condition_id,
                "token_id": candidate.token_id,
                "outcome": candidate.outcome,
                "title": candidate.title,
                "category": candidate.category,
                "event_slug": candidate.event_slug,
                "ask": float(ask or 0.0),
                "ask_size": float(ask_size or 0.0),
                "sports_goal_entry": sports_goal_entry,
                "fees_enabled": candidate.fees_enabled,
                "taker_fee_rate": candidate.taker_fee_rate,
            }
        )

    applied_order_latency_ms = 0.0
    delayed_goal_entries = [
        item
        for item in candidates_with_asks
        if item.get("sports_goal_entry")
        and not (
            (position := store.positions.get((str(item["market_id"]), str(item["outcome"]))))
            and position.status == "open"
        )
    ]
    if delayed_goal_entries:
        latency_started = time.perf_counter()
        min_goal_ask = settings.sports_goal_min_ask
        max_goal_ask = settings.sports_goal_max_ask
        # Already-fillable quotes must not be refreshed — the next print is
        # almost always worse (closer to 100¢) as the book catches the goal.
        ready_entries = [
            item
            for item in delayed_goal_entries
            if min_goal_ask <= float(item.get("ask") or 0.0) <= max_goal_ask
            and float(item.get("ask_size") or 0.0) > 0.0
        ]
        missing_entries = [
            item for item in delayed_goal_entries if item not in ready_entries
        ]
        sleep_task = (
            asyncio.create_task(asyncio.sleep(entry_latency_ms / 1000.0))
            if entry_latency_ms > 0
            else None
        )
        refreshed: dict[str, tuple[float | None, float]] = {
            str(item["token_id"]): (float(item["ask"]), float(item["ask_size"]))
            for item in ready_entries
        }
        if missing_entries and settings.sports_goal_ask_hunt_ms > 0:
            hunted = await _hunt_goal_asks(
                client,
                [str(item["token_id"]) for item in missing_entries],
                clob_feed,
                settings,
                budget_ms=settings.sports_goal_ask_hunt_ms,
                min_ask=min_goal_ask,
                max_ask=max_goal_ask,
            )
            for token_id, quote in hunted.items():
                ask, size = quote
                if ask is None:
                    continue
                previous = refreshed.get(token_id)
                if previous and previous[0] is not None and min_goal_ask <= previous[0] <= max_goal_ask:
                    continue
                if previous and previous[0] is not None and 0 < previous[0] < ask and previous[0] < min_goal_ask:
                    if ask < min_goal_ask:
                        continue
                if ask > max_goal_ask:
                    continue
                refreshed[token_id] = (float(ask), float(size))
        if sleep_task is not None:
            await sleep_task
        for item in delayed_goal_entries:
            token_id = str(item["token_id"])
            current_ask = float(item.get("ask") or 0.0)
            refreshed_ask, refreshed_size = refreshed.get(token_id, (None, 0.0))
            if min_goal_ask <= current_ask <= max_goal_ask and float(item.get("ask_size") or 0.0) > 0.0:
                pass
            elif refreshed_ask is not None and refreshed_ask > 0:
                item["ask"] = float(refreshed_ask)
                item["ask_size"] = float(refreshed_size)
            for diagnostic in sports_candidates:
                if (
                    diagnostic["market_id"] == item["market_id"]
                    and diagnostic["outcome"] == item["outcome"]
                ):
                    diagnostic["ask"] = item["ask"]
                    diagnostic["ask_size"] = item["ask_size"]
                    diagnostic["size_usd"] = (
                        size_order(
                            float(item["ask"]),
                            float(item["ask_size"]),
                            settings,
                            min_ask=settings.sports_goal_min_ask,
                            max_order_usd=settings.sports_goal_max_order_usd,
                        )
                        or 0.0
                    )
                    diagnostic["paper_latency_ms"] = round(
                        (time.perf_counter() - latency_started) * 1000.0,
                        2,
                    )
                    break
        applied_order_latency_ms = (time.perf_counter() - latency_started) * 1000.0

    cycle_ts = int(time.time())
    entry_result = run_entries(store, settings, candidates_with_asks, ts=cycle_ts)
    # Mark which football rows actually opened a paper position this cycle.
    for item in sports_candidates:
        position = store.positions.get((item["market_id"], item["outcome"]))
        if position is not None and position.opened_ts == cycle_ts:
            item["decision"] = "entrada ejecutada"
        elif float(item["ask"]) < (
            settings.sports_goal_min_ask
            if item.get("sports_goal_entry")
            else settings.min_ask
        ):
            item["decision"] = "ask bajo el umbral"
        elif item.get("sports_goal_entry") and float(item["ask"]) > settings.sports_goal_max_ask:
            item["decision"] = "ask sin edge"
        elif float(item["size_usd"]) < settings.min_order_usd:
            item["decision"] = "profundidad insuficiente"
        elif position is not None and position.status == "open":
            item["decision"] = "ya en cartera"
        else:
            item["decision"] = "candidato"
    # "Ready" must mean that an executable book still exists. A confirmed
    # score can make a line mathematically certain after its asks have already
    # vanished; calling that ready confused an eligible score with a fill.
    open_positions = store.open_positions()
    for match in watchlist_matches:
        event_slug = str(match.get("event_slug") or "")
        event_rows = [row for row in sports_candidates if row.get("event_slug") == event_slug]
        open_count = sum(1 for position in open_positions if position.event_slug == event_slug)
        match["open_position_count"] = open_count
        if not match.get("ready"):
            continue
        if any(row.get("decision") == "entrada ejecutada" for row in event_rows):
            match["ready"] = False
            match["entry_block_reason"] = f"entrada ejecutada · {open_count} abiertas"
        elif not event_rows or all(
            row.get("decision")
            in {"ask bajo el umbral", "ask sin edge", "profundidad insuficiente", "ya en cartera"}
            for row in event_rows
        ):
            match["ready"] = False
            match["entry_block_reason"] = (
                f"sin ask en nuevas líneas · {open_count} abiertas"
                if open_count
                else "mercados sin ask"
            )
    # Keep one best-priced outcome per match so the panel shows the actual
    # side that can be entered rather than duplicating the opposing leg.
    best_by_market: dict[str, dict[str, Any]] = {}
    for item in sports_candidates:
        current = best_by_market.get(item["market_id"])
        if current is None or float(item["ask"]) > float(current["ask"]):
            best_by_market[item["market_id"]] = item
    sports_candidates = list(best_by_market.values())
    sports_candidates.sort(
        key=lambda item: (
            item["decision"] == "entrada ejecutada",
            item["goal_recent"],
            float(item["ask"]),
        ),
        reverse=True,
    )
    for reason, count in temporal_skips.items():
        entry_result.skipped_reasons[reason] = entry_result.skipped_reasons.get(reason, 0) + count
    return CycleResult(
        considered=entry_result.considered,
        signals=entry_result.signals,
        trades=entry_result.trades,
        exits=exits,
        clob_ws_hits=clob_ws_hits,
        clob_rest_tokens=len(missing_token_ids),
        order_latency_ms=applied_order_latency_ms,
        sports_candidates=sports_candidates[:12],
        watchlist_matches=watchlist_matches[:30],
        skipped_reasons=entry_result.skipped_reasons,
    )
