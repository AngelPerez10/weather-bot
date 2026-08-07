from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from typing import Any

logger = logging.getLogger(__name__)

import httpx

from snipe_bot.arb_monitor import ArbMonitor, build_scan_events
from snipe_bot.config import Settings
from snipe_bot.clob_ws import ClobBookFeed
from snipe_bot.kickoff import KickoffShadowFeed
from snipe_bot.models import SignalRow
from snipe_bot.polymarket import (
    MarketCandidate,
    MarketDiscovery,
    fetch_best_asks,
    fetch_mlb_daily_markets,
)
from snipe_bot.persistence import StatePersistence
from snipe_bot.store import PaperStore
from snipe_bot.strategy import CycleResult, run_cycle, run_redeems
from snipe_bot.sports import SportradarFeed, SportsFeed, watchlist_match_finished
from snipe_bot.watchlist import SportsWatchlist


class Worker:
    def __init__(
        self,
        store: PaperStore,
        settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self._client = client
        self._owns_client = client is None
        # The exhaustive MLB underround scan must never occupy the HTTP pool
        # used by the goal-to-order lane. Tests/injected clients stay shared;
        # production owns a second, smaller keep-alive pool.
        self._arb_client: httpx.AsyncClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._last_cycle: dict[str, Any] | None = None
        score_checkpoint_path = settings.state_path.parent / "sports_scores.json"
        self._sports_feed = (
            SportsFeed(
                settings.sports_feed_url,
                manual_only=settings.sports_manual_only,
                score_checkpoint_path=score_checkpoint_path,
                goal_window_seconds=settings.sports_goal_window_seconds,
            )
            if client is None
            else None
        )
        self._sportradar_feed = (
            SportradarFeed(
                api_key=settings.sportradar_api_key,
                push_url=settings.sportradar_push_url,
                schedule_url=settings.sportradar_schedule_url,
                access_level=settings.sportradar_access_level,
                language=settings.sportradar_language,
                schedule_poll_sec=settings.sportradar_schedule_poll_sec,
                manual_only=settings.sports_manual_only,
                score_fallback_enabled=settings.sports_score_fallback_enabled,
                score_fallback_url=settings.sports_score_fallback_url,
                score_fallback_poll_sec=settings.sports_score_fallback_poll_sec,
                flashscore_enabled=settings.sports_flashscore_enabled,
                flashscore_url=settings.sports_flashscore_url,
                flashscore_fsign=settings.sports_flashscore_fsign,
                flashscore_poll_sec=settings.sports_flashscore_poll_sec,
                flashscore_direct_poll_sec=settings.sports_flashscore_direct_poll_sec,
            )
            if client is None and settings.sportradar_api_key
            else None
        )
        if self._sports_feed is not None:
            self._sports_feed.attach_external(self._sportradar_feed)
        kickoff_usage_path = settings.state_path.parent / "kickoff_shadow_usage.json"
        self._kickoff_shadow = (
            KickoffShadowFeed(
                api_key=settings.kickoff_api_key,
                base_url=settings.kickoff_base_url,
                poll_sec=settings.kickoff_shadow_poll_sec,
                idle_poll_sec=settings.kickoff_shadow_idle_poll_sec,
                daily_budget=settings.kickoff_shadow_daily_budget,
                usage_path=kickoff_usage_path,
            )
            if client is None and settings.kickoff_shadow_enabled and settings.kickoff_api_key
            else None
        )
        if self._kickoff_shadow is not None and self._sports_feed is not None:
            self._kickoff_shadow.set_primary_lookup(self._sports_feed.snapshot_for)
        self._market_discovery = MarketDiscovery(settings.market_refresh_sec) if client is None else None
        watchlist_path = settings.watchlist_path
        if not watchlist_path.is_absolute():
            watchlist_path = settings.state_path.parent / watchlist_path.name
        self._watchlist = SportsWatchlist(watchlist_path)
        if self._market_discovery is not None:
            self._market_discovery.set_watchlist(self._watchlist.items())
        self._clob_feed = ClobBookFeed(settings.clob_ws_url) if client is None else None
        self._next_redeem_at = 0.0
        self._redeem_task: asyncio.Task[int] | None = None
        self._pending_exits = 0
        self._redeem_retry_state: dict[str, tuple[int, float]] = {}
        self._cycle_latencies_ms: deque[float] = deque(maxlen=512)
        self._goal_reactions_ms: deque[float] = deque(maxlen=512)
        self._arb_monitor = ArbMonitor(settings)
        self._next_arb_scan_at = 0.0
        self._arb_scan_task: asyncio.Task[None] | None = None
        self._arb_mlb_candidates: list[MarketCandidate] = []
        self._arb_mlb_next_refresh_at = 0.0
        self._arb_mlb_last_refresh_ts = 0
        self._arb_mlb_last_error: str | None = None
        self._persistence = (
            StatePersistence(
                store,
                database_url=settings.database_url,
                instance_id=settings.database_instance_id,
                flush_delay_ms=settings.persistence_flush_delay_ms,
            )
            if client is None
            else None
        )

    @property
    def status(self) -> str:
        return self.store.status

    @property
    def last_cycle(self) -> dict[str, Any] | None:
        return self._last_cycle

    def sports_external_health(self) -> dict[str, Any]:
        if self._sportradar_feed is None:
            health: dict[str, Any] = {"enabled": False, "provider": "sportradar"}
        else:
            health = {"provider": "sportradar", **self._sportradar_feed.health()}
        if self._sports_feed is not None:
            sports = self._sports_feed.health()
            health["polymarket_goal_events"] = sports.get("polymarket_goal_events", 0)
            health["gamma_goal_events"] = sports.get("gamma_goal_events", 0)
            health["polymarket_ws_connected"] = sports.get("connected_task", False)
        else:
            health.setdefault("polymarket_goal_events", 0)
            health.setdefault("gamma_goal_events", 0)
            health.setdefault("polymarket_ws_connected", False)
        if self._kickoff_shadow is not None:
            kickoff = self._kickoff_shadow.health()
            kickoff["hot_lane_enabled"] = self.settings.kickoff_hot_lane_enabled
            health["kickoff_shadow"] = kickoff
        return health

    def performance_health(self) -> dict[str, Any]:
        """Rolling latency percentiles without touching the trading hot path."""

        return {
            "cycle_ms": _latency_summary(self._cycle_latencies_ms),
            "goal_to_cycle_ms": _latency_summary(self._goal_reactions_ms),
            "poll_fallback_ms": round(self.settings.poll_sec * 1000.0, 2),
        }

    def sports_watchlist(self) -> list[dict[str, Any]]:
        return self._watchlist.items()

    def persistence_health(self) -> dict[str, Any]:
        if self._persistence is None:
            return {"enabled": False, "running": False}
        return self._persistence.health()

    def arbitrage_monitor_stats(self) -> dict[str, object]:
        stats = self._arb_monitor.stats()
        stats["mlb_daily"] = {
            "enabled": self.settings.arb_mlb_daily_enabled,
            "events": len({candidate.event_slug for candidate in self._arb_mlb_candidates}),
            "binary_markets": len(
                {candidate.condition_id for candidate in self._arb_mlb_candidates}
            ),
            "candidate_legs": len(self._arb_mlb_candidates),
            "last_refresh_ts": self._arb_mlb_last_refresh_ts,
            "last_error": self._arb_mlb_last_error,
        }
        return stats

    async def _refresh_arb_mlb(self, client: httpx.AsyncClient) -> None:
        if not self.settings.arb_mlb_daily_enabled:
            self._arb_mlb_candidates = []
            return
        now = time.monotonic()
        if now < self._arb_mlb_next_refresh_at:
            return
        self._arb_mlb_next_refresh_at = now + max(10.0, self.settings.arb_mlb_refresh_sec)
        try:
            candidates = await fetch_mlb_daily_markets(client, self.settings)
        except Exception as exc:
            # Retain the previous slate through transient Gamma failures. MLB
            # discovery is not allowed to interrupt soccer's hot goal lane.
            self._arb_mlb_last_error = type(exc).__name__
            logger.warning("MLB daily discovery failed: %s", type(exc).__name__)
            return
        self._arb_mlb_candidates = candidates
        self._arb_mlb_last_refresh_ts = int(time.time())
        self._arb_mlb_last_error = None

    def _maybe_start_arb_scan(self, client: httpx.AsyncClient) -> None:
        """Run shadow arbitrage away from the score/order heartbeat.

        An exhaustive underround pass may need hundreds of CLOB REST
        fallbacks. Awaiting it in ``_loop`` froze live scores and goal entry
        for tens of seconds even though the provider feeds were current.
        """

        if self._arb_scan_task is not None and self._arb_scan_task.done():
            try:
                self._arb_scan_task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Background arbitrage scan failed")
            self._arb_scan_task = None
        if self.store.status != "running" or not self.settings.arb_monitor_enabled:
            return
        if self._arb_scan_task is not None:
            return
        now = time.perf_counter()
        if now < self._next_arb_scan_at:
            return
        self._next_arb_scan_at = now + self.settings.arb_scan_every_sec
        self._arb_scan_task = asyncio.create_task(
            self._run_arb_scan(client),
            name="shadow-arbitrage-scan",
        )

    async def _run_arb_scan(self, client: httpx.AsyncClient) -> None:
        discovery = self._market_discovery
        if discovery is None:
            return
        await self._refresh_arb_mlb(client)
        # Underround is an MLB-only lane. The operator's manual soccer
        # watchlist belongs exclusively to the confirmed-goal strategy.
        candidates = list(self._arb_mlb_candidates)
        if not candidates:
            return
        candidates = list(
            {
                (candidate.condition_id, candidate.token_id): candidate
                for candidate in candidates
            }.values()
        )
        events = [
            event
            for event in build_scan_events(candidates)
            if event.get("kind") == "parity"
        ]
        # build_scan_events emits the two complementary parity legs together.
        # Preserve that order so both books land in the same /books batch.
        token_ids = list(dict.fromkeys(
            str(leg["token_id"])
            for event in events
            for leg in event["legs"]
        ))
        asks_by_token: dict[str, tuple[float, float]] = {}
        if self._clob_feed is not None:
            for token_id, quote in self._clob_feed.get_many(token_ids).items():
                ask, ask_size = quote
                if ask is not None and ask > 0.0:
                    asks_by_token[token_id] = (ask, ask_size)
        missing = [tid for tid in token_ids if tid not in asks_by_token]
        if missing:
            fetched = await fetch_best_asks(client, missing, self.settings)
            for token_id, quote in fetched.items():
                ask, ask_size = quote
                if ask is not None and ask > 0.0:
                    asks_by_token[token_id] = (ask, ask_size)
        hit_events = self._arb_monitor.scan(events, asks_by_token)
        if self.settings.arb_paper_execution_enabled and hit_events:
            await self._execute_arb_packages(client, hit_events)

    async def _execute_arb_packages(
        self,
        client: httpx.AsyncClient,
        hit_events: list[object],
    ) -> None:
        executed = 0
        limit = max(0, int(self.settings.arb_paper_max_packages_per_scan))
        for event in hit_events:
            if executed >= limit:
                break
            kind = str(event.get("kind") if isinstance(event, dict) else getattr(event, "kind", ""))
            if kind != "parity":
                self._arb_monitor.record_paper_skip("multi_shadow_only")
                continue
            if self.store.status != "running":
                self._arb_monitor.record_paper_skip("paused")
                return

            latency = max(0.0, self.settings.arb_paper_order_latency_ms) / 1000.0
            if latency:
                await asyncio.sleep(latency)

            raw_legs = event.get("legs", []) if isinstance(event, dict) else getattr(event, "legs", [])
            token_ids = [str(leg.get("token_id") or "") for leg in raw_legs if isinstance(leg, dict)]
            if len(token_ids) != 2 or not all(token_ids):
                self._arb_monitor.record_paper_skip("invalid_package")
                continue
            # Re-read both books after simulated order latency. A stale hit
            # must disappear instead of becoming an imaginary paper profit.
            refreshed = await fetch_best_asks(client, token_ids, self.settings)
            fresh_quotes = {
                token_id: (float(ask), float(size))
                for token_id, (ask, size) in refreshed.items()
                if ask is not None and float(ask) > 0.0
            }
            package = self._arb_monitor.evaluate(event, fresh_quotes)
            if package is None or package.get("class") != "hit":
                self._arb_monitor.record_paper_skip("price_moved")
                continue

            legs = list(package.get("legs") or [])
            if len(legs) != 2:
                self._arb_monitor.record_paper_skip("invalid_package")
                continue
            shares = float(package.get("package_shares") or 0.0)
            if shares <= 0.0:
                self._arb_monitor.record_paper_skip("invalid_size")
                continue

            fills: list[dict[str, Any]] = []
            invalid = False
            for leg in legs:
                market_id = str(leg.get("market_id") or "")
                outcome = str(leg.get("outcome") or leg.get("name") or "")
                price = float(leg.get("ask") or 0.0)
                if not market_id or not outcome or price <= 0.0:
                    invalid = True
                    break
                fee_rate = float(leg.get("fee_rate") or 0.0) if leg.get("fees_enabled") else 0.0
                notional = shares * price
                fee = round(shares * fee_rate * price * (1.0 - price), 5)
                fills.append(
                    {
                        **leg,
                        "market_id": market_id,
                        "outcome": outcome,
                        "price": price,
                        "notional": notional,
                        "fee": fee,
                    }
                )
            if invalid:
                self._arb_monitor.record_paper_skip("invalid_package")
                continue

            duplicate = any(
                (leg["market_id"], leg["outcome"]) in self.store.positions
                and self.store.positions[(leg["market_id"], leg["outcome"])].status == "open"
                for leg in fills
            )
            total_notional = sum(float(leg["notional"]) for leg in fills)
            total_fees = sum(float(leg["fee"]) for leg in fills)
            skip_reason: str | None = None
            if duplicate:
                skip_reason = "duplicate_package"
            elif self.store.deployed_usd() + total_notional > self.settings.max_deploy_usd:
                skip_reason = "deploy_cap"
            elif self.store.equity_metrics()["cash_available"] < total_notional + total_fees:
                skip_reason = "insufficient_cash"

            now = int(time.time())
            for leg in fills:
                event_slug = str(leg.get("event_slug") or package.get("slug") or "")
                paper_category = "arb_mlb" if event_slug.casefold().startswith("mlb-") else "arb_parity"
                self.store.record_signal(
                    SignalRow(
                        market_id=str(leg["market_id"]),
                        title=str(leg.get("title") or package.get("title") or "Underround"),
                        outcome=str(leg["outcome"]),
                        category=paper_category,
                        ask=float(leg["price"]),
                        size_usd=float(leg["notional"]),
                        qualified=skip_reason is None,
                        ts=now,
                    )
                )
            if skip_reason is not None:
                self._arb_monitor.record_paper_skip(skip_reason)
                continue

            # Every leg has already passed one shared validation snapshot;
            # synchronous paper writes keep the package contiguous.
            for leg in fills:
                event_slug = str(leg.get("event_slug") or package.get("slug") or "")
                paper_category = "arb_mlb" if event_slug.casefold().startswith("mlb-") else "arb_parity"
                self.store.record_buy(
                    market_id=str(leg["market_id"]),
                    token_id=str(leg.get("token_id") or ""),
                    outcome=str(leg["outcome"]),
                    title=str(leg.get("title") or package.get("title") or "Underround"),
                    category=paper_category,
                    price=float(leg["price"]),
                    notional_usd=float(leg["notional"]),
                    ts=now,
                    event_slug=event_slug or None,
                    fee_usd=float(leg["fee"]),
                )
            self._arb_monitor.record_paper_execution(
                package=package,
                notional_usd=total_notional,
                fees_usd=total_fees,
                legs=len(fills),
            )
            executed += 1

    def start_persistence(self) -> None:
        if self._persistence is not None:
            self._persistence.start()

    def add_sports_watch(self, query: str) -> dict[str, Any]:
        if len(self._watchlist.items()) >= self.settings.sports_watchlist_max:
            raise ValueError(
                f"Capacidad completa: máximo {self.settings.sports_watchlist_max} partidos simultáneos. "
                "Quita uno antes de agregar otro."
            )
        item = self._watchlist.add(query)
        if self._market_discovery is not None:
            self._market_discovery.set_watchlist(self._watchlist.items())
        if self._sportradar_feed is not None:
            self._sportradar_feed.request_schedule_refresh()
        return item

    def remove_sports_watch(self, item_id: str) -> bool:
        removed = self._watchlist.remove(item_id)
        if removed and self._market_discovery is not None:
            self._market_discovery.set_watchlist(self._watchlist.items())
        return removed

    def _consume_goal_trigger(self) -> str | None:
        """Consume duplicate provider signals as one goal wake-up."""

        kickoff = bool(
            self.settings.kickoff_hot_lane_enabled
            and self._kickoff_shadow is not None
            and self._kickoff_shadow.consume_goal_signal()
        )
        if kickoff:
            self._promote_kickoff_goal_snapshots()
        sportradar = bool(
            self._sportradar_feed is not None and self._sportradar_feed.consume_goal_signal()
        )
        polymarket = bool(self._sports_feed is not None and self._sports_feed.consume_goal_signal())
        if sportradar:
            return "sportradar_goal"
        if kickoff:
            return "kickoff_goal"
        if polymarket:
            return "polymarket_goal"
        return None

    def _promote_kickoff_goal_snapshots(self) -> None:
        if (
            not self.settings.kickoff_hot_lane_enabled
            or self._kickoff_shadow is None
            or self._sports_feed is None
        ):
            return
        for snapshot in self._kickoff_shadow.recent_goal_snapshots():
            self._sports_feed.seed_snapshot(snapshot)

    async def _wait_for_goal_trigger(self, timeout: float) -> str | None:
        immediate = self._consume_goal_trigger()
        if immediate or timeout <= 0:
            return immediate
        confirmation_delay = self._goal_confirmation_delay()
        confirmation_wake = confirmation_delay is not None
        if confirmation_delay is not None:
            # Skip the ordinary scheduled pass and wake exactly once when the
            # latest score is old enough to enter.
            timeout = confirmation_delay
        waits: dict[asyncio.Task[bool], str] = {}
        if self._sportradar_feed is not None:
            waits[
                asyncio.create_task(self._sportradar_feed.wait_for_goal(timeout))
            ] = "sportradar_goal"
        if self._sports_feed is not None:
            waits[
                asyncio.create_task(self._sports_feed.wait_for_goal(timeout))
            ] = "polymarket_goal"
        if self.settings.kickoff_hot_lane_enabled and self._kickoff_shadow is not None:
            waits[
                asyncio.create_task(self._kickoff_shadow.wait_for_goal(timeout))
            ] = "kickoff_goal"
        if self._clob_feed is not None and self._goal_retry_active():
            waits[
                asyncio.create_task(self._clob_feed.wait_for_update(timeout))
            ] = "clob_update"
        if not waits:
            await asyncio.sleep(timeout)
            return "goal_confirmation" if confirmation_wake else None
        done, pending = await asyncio.wait(
            waits,
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        triggered = [waits[task] for task in done if not task.cancelled() and task.result()]
        if "kickoff_goal" in triggered:
            self._promote_kickoff_goal_snapshots()
        # A single goal is commonly reported by both providers. Clear the
        # second signal so it cannot create a duplicate entry cycle.
        duplicate = self._consume_goal_trigger()
        if "sportradar_goal" in triggered or duplicate == "sportradar_goal":
            return "sportradar_goal"
        if "kickoff_goal" in triggered or duplicate == "kickoff_goal":
            return "kickoff_goal"
        if "polymarket_goal" in triggered or duplicate == "polymarket_goal":
            return "polymarket_goal"
        if "clob_update" in triggered:
            return "clob_update"
        return "goal_confirmation" if confirmation_wake else None

    def _goal_confirmation_delay(self) -> float | None:
        confirmation_ms = self.settings.sports_goal_confirmation_seconds * 1000.0
        if confirmation_ms <= 0:
            return None
        ages = [
            age
            for feed in (self._sportradar_feed, self._sports_feed, self._hot_kickoff_feed())
            if feed is not None
            for age in [feed.goal_age_ms()]
            if age is not None and 0.0 <= age < confirmation_ms
        ]
        if not ages:
            return None
        return max(0.001, (confirmation_ms - max(ages)) / 1000.0)

    def _goal_confirmation_timeout(self, timeout: float) -> float:
        """Wake exactly when a provisional score becomes entry-eligible."""
        delay = self._goal_confirmation_delay()
        return delay if delay is not None else timeout

    def _goal_retry_active(self) -> bool:
        """Limit CLOB-driven wakeups to the short post-goal retry window."""

        ceiling_ms = self.settings.sports_goal_window_seconds * 1000.0
        return any(
            age is not None and 0.0 <= age <= ceiling_ms
            for feed in (self._sportradar_feed, self._sports_feed, self._hot_kickoff_feed())
            if feed is not None
            for age in [feed.goal_age_ms()]
        )

    def _goal_age_ms(self, trigger: str) -> float | None:
        if trigger == "sportradar_goal" and self._sportradar_feed is not None:
            return self._sportradar_feed.goal_age_ms()
        if trigger == "polymarket_goal" and self._sports_feed is not None:
            return self._sports_feed.goal_age_ms()
        if trigger == "kickoff_goal" and self._hot_kickoff_feed() is not None:
            return self._kickoff_shadow.goal_age_ms()
        if trigger == "goal_confirmation":
            ages = [
                age
                for feed in (self._sportradar_feed, self._sports_feed, self._hot_kickoff_feed())
                if feed is not None
                for age in [feed.goal_age_ms()]
                if age is not None
            ]
            return max(ages) if ages else None
        return None

    def _publish_external_goal_to_dashboard(self, trigger: str) -> None:
        """Patch the score stream before the heavier trading cycle finishes."""

        if trigger != "sportradar_goal" or self._sportradar_feed is None or self._last_cycle is None:
            return
        health = self._sportradar_feed.health()
        score = str(health.get("last_goal_score") or "").strip()
        home = str(health.get("last_goal_home") or "").strip()
        away = str(health.get("last_goal_away") or "").strip()
        if not score or not home or not away:
            return

        def compact(value: Any) -> str:
            return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())

        home_key = compact(home)
        away_key = compact(away)
        changed = False
        matches: list[dict[str, Any]] = []
        for raw in self._last_cycle.get("watchlist_matches") or []:
            match = dict(raw)
            title_key = compact(match.get("title"))
            team_match = (
                compact(match.get("home_team")) == home_key
                and compact(match.get("away_team")) == away_key
            ) or (home_key in title_key and away_key in title_key)
            if team_match and match.get("score") != score:
                match["score"] = score
                match["goal_team"] = health.get("last_goal_team")
                match["goal_recent"] = True
                match["source"] = "flashscore_direct"
                changed = True
            matches.append(match)
        if not changed:
            return
        cycle = dict(self._last_cycle)
        cycle["watchlist_matches"] = matches
        cycle["trigger"] = trigger
        cycle["ts"] = int(time.time())
        self._last_cycle = cycle

    def _hot_kickoff_feed(self) -> KickoffShadowFeed | None:
        if self.settings.kickoff_hot_lane_enabled:
            return self._kickoff_shadow
        return None

    def _remove_finished_sports(self, result: CycleResult) -> int:
        finished_ids = {
            str(item_id)
            for match in result.watchlist_matches
            if watchlist_match_finished(match)
            for item_id in match.get("watchlist_ids") or []
        }
        active_by_id = {
            str(item_id): match
            for match in result.watchlist_matches
            for item_id in match.get("watchlist_ids") or []
            if item_id
        }
        if self._market_discovery is not None:
            # Gamma marks closed/ended events as terminal even when the sports
            # feed has already dropped the fixture (so there is no board row).
            # Those orphans never appear in ``watchlist_matches`` and used to
            # linger in Lista forever — prune them as soon as Gamma says done.
            terminal_ids = self._market_discovery.consume_terminal_watch_ids()
            for item_id in terminal_ids:
                match = active_by_id.get(str(item_id))
                if match is None:
                    # A missing Gamma row can be pagination or a brief outage;
                    # it is not enough evidence to erase a manual watch.
                    continue
                if match.get("live") is True and not watchlist_match_finished(match):
                    continue
                # Orphans and post-kickoff non-live rows (2.5h grace) are
                # finished even when Gamma has not flipped closed yet.
                if watchlist_match_finished(match):
                    finished_ids.add(str(item_id))
        removed = sum(1 for item_id in finished_ids if self._watchlist.remove(item_id))
        if removed and self._market_discovery is not None:
            self._market_discovery.set_watchlist(self._watchlist.items())
        return removed

    def start(self) -> None:
        self.start_persistence()
        self.store.status = "running"
        self.store.save()
        if self._task is None or self._task.done():
            if self._sports_feed is not None:
                self._sports_feed.start()
            if self._sportradar_feed is not None:
                self._sportradar_feed.start()
            if self._clob_feed is not None:
                self._clob_feed.start()
            if self._kickoff_shadow is not None:
                self._kickoff_shadow.start()
            self._task = asyncio.create_task(self._loop())

    def pause(self) -> None:
        self.store.status = "paused"
        self.store.save()

    async def stop(self) -> None:
        previous_status = self.store.status
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._sports_feed is not None:
            await self._sports_feed.stop()
        if self._sportradar_feed is not None:
            await self._sportradar_feed.stop()
        if self._market_discovery is not None:
            await self._market_discovery.stop()
        if self._clob_feed is not None:
            await self._clob_feed.stop()
        if self._kickoff_shadow is not None:
            await self._kickoff_shadow.stop()
        if self._arb_scan_task is not None and not self._arb_scan_task.done():
            self._arb_scan_task.cancel()
            await asyncio.gather(self._arb_scan_task, return_exceptions=True)
        self._arb_scan_task = None
        # This is called by FastAPI during a process/systemd shutdown.  Keep
        # the operator's intent persisted so a VPS restart can resume a bot
        # that was running, while an intentionally paused desk stays paused.
        # The dashboard has no separate destructive "stop" action.
        self.store.status = previous_status if previous_status in {"running", "paused"} else "stopped"
        self.store.save()
        if self._persistence is not None:
            await self._persistence.stop()

    async def _loop(self) -> None:
        client = self._client
        if client is None:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    self.settings.http_read_timeout_sec,
                    connect=self.settings.http_connect_timeout_sec,
                ),
                limits=httpx.Limits(
                    max_connections=max(80, self.settings.http_keepalive_connections * 2),
                    max_keepalive_connections=self.settings.http_keepalive_connections,
                    keepalive_expiry=60.0,
                ),
                trust_env=False,
            )
            self._client = client
            self._arb_client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    self.settings.http_read_timeout_sec,
                    connect=self.settings.http_connect_timeout_sec,
                ),
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=60.0,
                ),
                trust_env=False,
            )

        try:
            cycle_trigger = "scheduled"
            while True:
                t0 = time.perf_counter()
                pending_goal = self._consume_goal_trigger()
                if pending_goal is not None:
                    cycle_trigger = pending_goal
                    self._publish_external_goal_to_dashboard(cycle_trigger)
                goal_reaction_ms = self._goal_age_ms(cycle_trigger)
                if self._redeem_task is not None and self._redeem_task.done():
                    try:
                        self._pending_exits += self._redeem_task.result()
                    except Exception:
                        logger.exception("Background redeem cycle failed")
                    self._redeem_task = None
                if t0 >= self._next_redeem_at and self._redeem_task is None:
                    self._next_redeem_at = t0 + self.settings.redeem_poll_sec
                    # Settlement does not affect whether a new candidate is
                    # certain enough to buy. Running it independently keeps
                    # 80-150ms Gamma resolution calls off the entry path.
                    self._redeem_task = asyncio.create_task(
                        run_redeems(
                            self.store,
                            self.settings,
                            client,
                            retry_state=self._redeem_retry_state,
                        ),
                        name="paper-redeems",
                    )
                try:
                    result = await run_cycle(
                        self.store,
                        self.settings,
                        client,
                        self._sports_feed,
                        self._market_discovery,
                        self._clob_feed,
                        False,
                        # Goal entries fire immediately (latency default 0) and hunt
                        # the reopened ask in-cycle instead of waiting for 100¢.
                        entry_latency_ms=self.settings.sports_order_latency_ms,
                        goal_fast_lane=cycle_trigger
                        in {
                            "sportradar_goal",
                            "kickoff_goal",
                            "polymarket_goal",
                            "goal_confirmation",
                            "clob_update",
                        },
                    )
                except Exception:
                    logger.exception("Worker cycle failed")
                    result = CycleResult()
                self._sync_kickoff_shadow(result)
                result.watchlist_removed += self._remove_finished_sports(result)
                result.exits += self._pending_exits
                self._pending_exits = 0
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self._cycle_latencies_ms.append(elapsed_ms)
                if goal_reaction_ms is not None:
                    self._goal_reactions_ms.append(goal_reaction_ms)
                self._last_cycle = _cycle_payload(
                    result,
                    elapsed_ms,
                    trigger=cycle_trigger,
                    goal_reaction_ms=goal_reaction_ms,
                    clob_health=self._clob_feed.health() if self._clob_feed is not None else None,
                )
                cycle_p95 = self.performance_health()["cycle_ms"]["p95"]
                if cycle_p95 is not None:
                    self._last_cycle["timings_ms"]["cycle_p95"] = cycle_p95
                self._maybe_start_arb_scan(self._arb_client or client)
                # Keep a fixed start-to-start cadence. Previously a 380ms
                # cycle plus sleep(1s) reacted every ~1.38s.
                remaining = max(0.0, self.settings.poll_sec - (time.perf_counter() - t0))
                cycle_trigger = await self._wait_for_goal_trigger(remaining) or "scheduled"
                self._publish_external_goal_to_dashboard(cycle_trigger)
        except asyncio.CancelledError:
            if self._redeem_task is not None and not self._redeem_task.done():
                self._redeem_task.cancel()
                await asyncio.gather(self._redeem_task, return_exceptions=True)
            if self._owns_client and self._client is not None:
                await self._client.aclose()
            if self._arb_client is not None:
                await self._arb_client.aclose()
                self._arb_client = None
            raise

    def _sync_kickoff_shadow(self, result: CycleResult) -> None:
        """Gate the quota-limited evaluator to currently active manual games."""

        if self._kickoff_shadow is None:
            return
        targets = {
            str(match.get("event_slug") or ""): str(match.get("title") or "")
            for match in result.watchlist_matches
            if match.get("external_active")
            and match.get("event_slug")
            and match.get("title")
            and not match.get("ended")
        }
        self._kickoff_shadow.set_watch_targets(targets)
        self._kickoff_shadow.set_active(bool(targets))


def _cycle_payload(
    result: CycleResult,
    elapsed_ms: float,
    *,
    trigger: str = "scheduled",
    goal_reaction_ms: float | None = None,
    clob_health: dict[str, int | bool | float | None] | None = None,
) -> dict[str, Any]:
    market_data: dict[str, Any] = {
        "clob_ws_hits": result.clob_ws_hits,
        "clob_rest_fallbacks": result.clob_rest_tokens,
    }
    if clob_health:
        market_data.update({f"clob_{key}": value for key, value in clob_health.items()})
    timings = {"cycle": round(elapsed_ms, 2)}
    if goal_reaction_ms is not None:
        timings["goal_to_cycle"] = round(goal_reaction_ms, 2)
    if result.order_latency_ms > 0:
        timings["paper_order_latency"] = round(result.order_latency_ms, 2)
    return {
        "considered": result.considered,
        "signals": result.signals,
        "trades": result.trades,
        "exits": result.exits,
        "market_data": market_data,
        "sports_candidates": result.sports_candidates,
        "watchlist_matches": result.watchlist_matches,
        "watchlist_removed": result.watchlist_removed,
        "trigger": trigger,
        "skipped_reasons": dict(result.skipped_reasons),
        "timings_ms": timings,
        "ts": int(time.time()),
    }


def _latency_summary(samples: deque[float]) -> dict[str, float | int | None]:
    values = sorted(samples)
    if not values:
        return {"samples": 0, "p50": None, "p95": None, "p99": None, "max": None}

    def percentile(fraction: float) -> float:
        index = min(len(values) - 1, max(0, round((len(values) - 1) * fraction)))
        return round(values[index], 2)

    return {
        "samples": len(values),
        "p50": percentile(0.50),
        "p95": percentile(0.95),
        "p99": percentile(0.99),
        "max": round(values[-1], 2),
    }
