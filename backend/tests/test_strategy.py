from __future__ import annotations

from pathlib import Path
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from snipe_bot.config import Settings
from snipe_bot.store import PaperStore
from snipe_bot.strategy import _is_goal_market, _is_next_goal_market, _is_supported_goal_product, run_entries, run_redeems, run_cycle, size_order
from snipe_bot.sports import SportsSnapshot


@pytest.mark.parametrize(
    ("title", "outcome", "expected"),
    [
        ("Burnley FC vs. Torino FC — Will Torino FC win?", "Yes", False),
        ("Burnley FC vs. Torino FC: O/U 0.5", "Over", True),
        ("Burnley FC vs. Torino FC: Both Teams to Score?", "Yes", False),
        ("Burnley FC vs. Torino FC: Both Teams to Score in Second Half", "Yes", False),
        ("AC Sparta Praha vs. Olympique Lyonnais: Olympique Lyonnais O/U 1.5", "Over", False),
    ],
)
def test_supported_goal_product_diagnostic(title: str, outcome: str, expected: bool) -> None:
    assert _is_supported_goal_product(title, outcome) is expected


def _candidate(
    *,
    market_id: str = "m1",
    token_id: str = "t1",
    outcome: str = "Over",
    title: str = "Home FC vs Away FC — O/U 0.5",
    category: str = "sports",
    ask: float = 0.99,
    ask_size: float = 1000.0,
) -> dict[str, Any]:
    return {
        "market_id": market_id,
        "token_id": token_id,
        "outcome": outcome,
        "title": title,
        "category": category,
        "ask": ask,
        "ask_size": ask_size,
    }


def test_size_full_order():
    s = Settings(order_usd=25, min_order_usd=2.5, max_loss_per_trade_usd=2.5, min_ask=0.98, dynamic_sizing=False)
    assert size_order(0.99, ask_size=1000, settings=s) == 2.5


def test_size_dynamic_by_price():
    s = Settings(order_usd=25, dynamic_max_order_usd=5, max_loss_per_trade_usd=2.5, min_order_usd=2.5, min_ask=0.98)
    assert size_order(0.98, ask_size=1000, settings=s) == pytest.approx(2.5)
    assert size_order(0.99, ask_size=1000, settings=s) == pytest.approx(2.5)
    assert size_order(0.995, ask_size=1000, settings=s) == pytest.approx(2.5)


def test_size_skip_below_min_ask():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    assert size_order(0.97, ask_size=1000, settings=s) is None


def test_size_depth_cap():
    s = Settings(order_usd=25, min_order_usd=2.5, max_loss_per_trade_usd=2.5, min_ask=0.98, dynamic_sizing=False)
    assert size_order(0.99, ask_size=10, settings=s) == pytest.approx(2.5)


def test_size_insufficient_depth():
    s = Settings(order_usd=25, min_order_usd=2.5, max_loss_per_trade_usd=2.5, min_ask=0.98)
    assert size_order(0.99, ask_size=2, settings=s) is None


def test_confirmed_goal_rejects_ask_below_goal_floor(tmp_path: Path):
    store = PaperStore(tmp_path / "goal-floor.json", bank_usd=1000.0)
    result = run_entries(
        store,
        Settings(),
        [
            {
                **_candidate(
                    market_id="goal-total",
                    token_id="goal-over",
                    outcome="Over",
                    title="Home vs Away — O/U 0.5",
                    category="sports",
                    ask=0.22,
                    ask_size=1000.0,
                ),
                "sports_goal_entry": True,
                "event_slug": "home-away",
            }
        ],
        ts=123,
    )

    assert result.trades == 0
    assert result.skipped_reasons["below_min_ask"] == 1
    assert store.open_positions() == []


def test_confirmed_goal_accepts_ask_at_goal_floor(tmp_path: Path):
    store = PaperStore(tmp_path / "goal-floor-ok.json", bank_usd=1000.0)
    result = run_entries(
        store,
        Settings(),
        [
            {
                **_candidate(
                    market_id="goal-total",
                    token_id="goal-over",
                    outcome="Over",
                    title="Home vs Away — O/U 0.5",
                    category="sports",
                    ask=0.70,
                    ask_size=1000.0,
                ),
                "sports_goal_entry": True,
                "event_slug": "home-away",
            }
        ],
        ts=123,
    )

    assert result.trades == 1
    assert store.open_positions()[0].avg_price == pytest.approx(0.70)


def test_confirmed_goal_uses_its_own_twenty_five_dollar_budget():
    settings = Settings()

    assert size_order(
        0.97,
        ask_size=1000.0,
        settings=settings,
        min_ask=settings.sports_goal_min_ask,
        max_order_usd=settings.sports_goal_max_order_usd,
    ) == pytest.approx(25.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("live", "expected_tokens"), [(False, []), (True, ["sport-token"])])
async def test_only_live_watched_sports_prewarm_books(
    tmp_path: Path,
    live: bool,
    expected_tokens: list[str],
):
    from snipe_bot.polymarket import MarketCandidate

    candidate = MarketCandidate(
        condition_id="sport-market",
        token_id="sport-token",
        outcome="Over",
        title="Arsenal FC vs Girona FC — Total Goals Over 0.5",
        slug="arsenal-girona-total",
        event_slug="arsenal-girona",
        category="sports",
        watchlist_ids=("watch-1",),
    )

    class Discovery:
        async def fetch(self, client, settings):
            return [candidate]

    class Sports:
        def snapshot_for(self, event_slug, title):
            return SportsSnapshot(
                slug=event_slug,
                # Gamma uses the competition abbreviation rather than the
                # generic sport name for Liga MX events.
                league="mex",
                home_team="Arsenal FC",
                away_team="Girona FC",
                status="live" if live else "scheduled",
                live=live,
                ended=False,
                score="0-0",
                period="1H" if live else None,
                elapsed="10:00" if live else None,
                updated_at=time.monotonic(),
            )

    class Clob:
        def __init__(self):
            self.tokens: list[str] = []

        def set_tokens(self, token_ids):
            self.tokens = list(token_ids)

        def get_many(self, token_ids, *, max_age_seconds=0.0):
            return {}

    store = PaperStore(tmp_path / "sports-live.json", bank_usd=1000.0)
    store.status = "running"
    clob = Clob()

    result = await run_cycle(
        store,
        Settings(sports_manual_only=True),
        AsyncMock(),
        sports_feed=Sports(),
        market_discovery=Discovery(),
        clob_feed=clob,
        check_redeems=False,
    )

    assert clob.tokens == expected_tokens
    assert result.watchlist_matches[0]["analyzing"] is live


@pytest.mark.asyncio
async def test_soccer_never_buys_on_high_ask_without_confirmed_goal(tmp_path: Path):
    from snipe_bot.polymarket import MarketCandidate

    candidate = MarketCandidate(
        condition_id="atlas-total",
        token_id="atlas-total-over",
        outcome="Over",
        title="Atlas FC vs. CF Monterrey — O/U 0.5",
        slug="atlas-monterrey-total",
        event_slug="atlas-monterrey",
        category="sports",
        watchlist_ids=("watch-1",),
    )

    class Discovery:
        async def fetch(self, client, settings):
            return [candidate]

    class Sports:
        def snapshot_for(self, event_slug, title):
            return SportsSnapshot(
                slug=event_slug,
                league="soccer",
                home_team="Atlas FC",
                away_team="CF Monterrey",
                status="live",
                live=True,
                ended=False,
                score="0-0",
                period="2H",
                elapsed="80:00",
                updated_at=time.monotonic(),
            )

    class Clob:
        def set_tokens(self, token_ids):
            return None

        def get_many(self, token_ids, *, max_age_seconds=0.0):
            return {token_id: (0.99, 100.0) for token_id in token_ids}

    store = PaperStore(tmp_path / "soccer-no-goal.json", bank_usd=1000.0)
    store.status = "running"
    result = await run_cycle(
        store,
        Settings(sports_manual_only=True, sports_soccer_goal_only=True),
        AsyncMock(),
        sports_feed=Sports(),
        market_discovery=Discovery(),
        clob_feed=Clob(),
        check_redeems=False,
    )

    assert result.trades == 0
    assert store.open_positions() == []
    assert result.watchlist_matches[0]["ready"] is False
    assert result.watchlist_matches[0]["entry_block_reason"] == "esperando próximo gol"


@pytest.mark.asyncio
async def test_provisional_goal_prewarms_but_waits_before_buying(tmp_path: Path):
    from snipe_bot.polymarket import MarketCandidate

    candidate = MarketCandidate(
        condition_id="match-total",
        token_id="match-over",
        outcome="Over",
        title="Atlas FC vs. CF Monterrey — O/U 0.5",
        slug="atlas-monterrey-total",
        event_slug="atlas-monterrey",
        category="sports",
        watchlist_ids=("watch-1",),
    )

    class Discovery:
        async def fetch(self, client, settings):
            return [candidate]

    class Sports:
        def snapshot_for(self, event_slug, title):
            return SportsSnapshot(
                slug=event_slug,
                league="soccer",
                home_team="Atlas FC",
                away_team="CF Monterrey",
                status="live",
                live=True,
                ended=False,
                score="0-1",
                period="1H",
                elapsed="28:00",
                updated_at=time.monotonic(),
                source="sportradar",
                goal_team="CF Monterrey",
                last_goal_at=time.monotonic(),
            )

    class Clob:
        def __init__(self):
            self.tokens: list[str] = []

        def set_tokens(self, token_ids):
            self.tokens = list(token_ids)

        def get_many(self, token_ids, *, max_age_seconds=0.0):
            return {token_id: (0.30, 100.0) for token_id in token_ids}

    store = PaperStore(tmp_path / "provisional-goal.json", bank_usd=1000.0)
    store.status = "running"
    clob = Clob()
    result = await run_cycle(
        store,
        Settings(sports_goal_confirmation_seconds=2.0),
        AsyncMock(),
        sports_feed=Sports(),
        market_discovery=Discovery(),
        clob_feed=clob,
        check_redeems=False,
    )

    assert result.trades == 0
    assert store.open_positions() == []
    assert clob.tokens == ["match-over"]
    assert result.watchlist_matches[0]["goal_confirmation_pending"] is True
    assert result.watchlist_matches[0]["entry_block_reason"] == "confirmando marcador"


@pytest.mark.asyncio
async def test_goal_entry_uses_special_threshold_and_post_latency_book(tmp_path: Path):
    from snipe_bot.polymarket import MarketCandidate

    candidate = MarketCandidate(
        condition_id="goal-market",
        token_id="goal-token",
        outcome="Over",
        title="Arsenal FC vs Girona FC — O/U 0.5",
        slug="arsenal-girona-total-0pt5",
        event_slug="arsenal-girona",
        category="sports",
        watchlist_ids=("watch-1",),
    )

    class Discovery:
        async def fetch(self, client, settings):
            return [candidate]

    class Sports:
        def snapshot_for(self, event_slug, title):
            return SportsSnapshot(
                slug=event_slug,
                league="mex",
                home_team="Arsenal FC",
                away_team="Girona FC",
                status="InProgress",
                live=True,
                ended=False,
                score="1-0",
                period="1H",
                elapsed="12",
                updated_at=time.monotonic(),
                source="sportradar",
                goal_team="Arsenal FC",
                last_goal_at=time.monotonic() - 3.0,
            )

    class Clob:
        def __init__(self):
            self.reads = 0

        def set_tokens(self, token_ids):
            return None

        def get_many(self, token_ids, *, max_age_seconds=0.0):
            self.reads += 1
            price = 0.30 if self.reads == 1 else 0.40
            return {token_id: (price, 100.0) for token_id in token_ids}

    store = PaperStore(tmp_path / "goal-latency.json", bank_usd=1000.0)
    store.status = "running"
    result = await run_cycle(
        store,
        Settings(sports_manual_only=True, sports_goal_min_ask=0.20),
        AsyncMock(),
        sports_feed=Sports(),
        market_discovery=Discovery(),
        clob_feed=Clob(),
        check_redeems=False,
        entry_latency_ms=1.0,
    )

    assert result.trades == 1
    assert result.order_latency_ms >= 1.0
    # Keep the first fillable ask from this cycle; later peeks are usually worse.
    assert store.open_positions()[0].avg_price == pytest.approx(0.30)


@pytest.mark.asyncio
async def test_goal_entry_hunts_missing_ask_instead_of_waiting_for_100c(tmp_path: Path, monkeypatch):
    from snipe_bot.polymarket import MarketCandidate
    import snipe_bot.strategy as strategy_mod

    candidate = MarketCandidate(
        condition_id="goal-market",
        token_id="goal-token",
        outcome="Over",
        title="CSD Xelajú MC vs. Aurora FC: O/U 0.5",
        slug="xelaju-aurora-ou-0pt5",
        event_slug="xelaju-aurora",
        category="sports",
        watchlist_ids=("watch-1",),
    )

    class Discovery:
        async def fetch(self, client, settings):
            return [candidate]

    class Sports:
        def snapshot_for(self, event_slug, title):
            return SportsSnapshot(
                slug=event_slug,
                league="gtm",
                home_team="CSD Xelajú MC",
                away_team="Aurora FC",
                status="InProgress",
                live=True,
                ended=False,
                score="1-0",
                period="1H",
                elapsed="22",
                updated_at=time.monotonic(),
                source="flashscore",
                goal_team="CSD Xelajú MC",
                last_goal_at=time.monotonic() - 0.05,
            )

    class Clob:
        def set_tokens(self, token_ids):
            return None

        def add_tokens(self, token_ids):
            return None

        def get_many(self, token_ids, *, max_age_seconds=0.0):
            return {}

    calls = {"n": 0}

    async def fake_fetch_best_asks(client, token_ids, settings=None, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            return {}
        return {token_id: (0.82, 50.0) for token_id in token_ids}

    monkeypatch.setattr(strategy_mod, "fetch_best_asks", fake_fetch_best_asks)

    store = PaperStore(tmp_path / "goal-hunt.json", bank_usd=1000.0)
    store.status = "running"
    result = await run_cycle(
        store,
        Settings(
            sports_manual_only=True,
            sports_goal_min_ask=0.70,
            sports_goal_ask_hunt_ms=200.0,
            sports_order_latency_ms=0.0,
        ),
        AsyncMock(),
        sports_feed=Sports(),
        market_discovery=Discovery(),
        clob_feed=Clob(),
        check_redeems=False,
        entry_latency_ms=0.0,
        goal_fast_lane=True,
    )

    assert calls["n"] >= 3
    assert result.trades == 1
    assert store.open_positions()[0].avg_price == pytest.approx(0.82)


@pytest.mark.asyncio
async def test_goal_entry_keeps_first_fillable_ask_instead_of_later_100c(tmp_path: Path, monkeypatch):
    from snipe_bot.polymarket import MarketCandidate
    import snipe_bot.strategy as strategy_mod

    candidate = MarketCandidate(
        condition_id="goal-market",
        token_id="goal-token",
        outcome="Over",
        title="CA Bucaramanga vs. Cúcuta Deportivo FC: O/U 2.5",
        slug="bucara-cucuta-ou-2pt5",
        event_slug="bucara-cucuta",
        category="sports",
        watchlist_ids=("watch-1",),
    )

    class Discovery:
        async def fetch(self, client, settings):
            return [candidate]

    class Sports:
        def snapshot_for(self, event_slug, title):
            return SportsSnapshot(
                slug=event_slug,
                league="col",
                home_team="CA Bucaramanga",
                away_team="Cúcuta Deportivo FC",
                status="InProgress",
                live=True,
                ended=False,
                score="2-1",
                period="2H",
                elapsed="70",
                updated_at=time.monotonic(),
                source="flashscore",
                goal_team="CA Bucaramanga",
                last_goal_at=time.monotonic() - 0.02,
            )

    class Clob:
        def set_tokens(self, token_ids):
            return None

        def add_tokens(self, token_ids):
            return None

        def get_many(self, token_ids, *, max_age_seconds=0.0):
            return {token_id: (0.82, 40.0) for token_id in token_ids}

    async def fake_fetch_best_asks(client, token_ids, settings=None, **kwargs):
        return {token_id: (0.98, 40.0) for token_id in token_ids}

    monkeypatch.setattr(strategy_mod, "fetch_best_asks", fake_fetch_best_asks)

    store = PaperStore(tmp_path / "goal-keep-ask.json", bank_usd=1000.0)
    store.status = "running"
    result = await run_cycle(
        store,
        Settings(
            sports_manual_only=True,
            sports_goal_min_ask=0.70,
            sports_goal_ask_hunt_ms=200.0,
            sports_order_latency_ms=0.0,
        ),
        AsyncMock(),
        sports_feed=Sports(),
        market_discovery=Discovery(),
        clob_feed=Clob(),
        check_redeems=False,
        entry_latency_ms=0.0,
        goal_fast_lane=True,
    )

    assert result.trades == 1
    assert store.open_positions()[0].avg_price == pytest.approx(0.82)


@pytest.mark.asyncio
async def test_goal_fast_lane_skips_unrelated_work(tmp_path: Path):
    from snipe_bot.polymarket import MarketCandidate

    goal_candidate = MarketCandidate(
        condition_id="goal-market",
        token_id="goal-token",
        outcome="Over",
        title="Home FC vs Away FC — O/U 0.5",
        slug="home-away-total",
        event_slug="home-away",
        category="sports",
        watchlist_ids=("watch-1",),
    )
    idle_candidate = MarketCandidate(
        condition_id="idle-market",
        token_id="idle-token",
        outcome="Over",
        title="Idle FC vs Other FC â€” O/U 0.5",
        slug="idle-other-total",
        event_slug="idle-other",
        category="sports",
        watchlist_ids=("watch-2",),
    )

    class Discovery:
        async def fetch(self, client, settings):
            return [goal_candidate, idle_candidate]

    class Sports:
        def set_watch_targets(self, targets):
            return None

        def snapshot_for(self, event_slug, title):
            is_goal_match = event_slug == "home-away"
            return SportsSnapshot(
                slug=event_slug,
                league="soccer",
                home_team="Home FC" if is_goal_match else "Idle FC",
                away_team="Away FC" if is_goal_match else "Other FC",
                status="live",
                live=True,
                ended=False,
                score="1-0" if is_goal_match else "0-0",
                period="1H",
                elapsed="10:00",
                updated_at=time.monotonic(),
                source="sportradar",
                goal_team="Home FC" if is_goal_match else None,
                last_goal_at=time.monotonic() - 0.2 if is_goal_match else None,
            )

    class Clob:
        def __init__(self):
            self.added: list[str] = []
            self.set_called = False

        def add_tokens(self, token_ids):
            self.added.extend(token_ids)

        def set_tokens(self, token_ids):
            self.set_called = True

        def get_many(self, token_ids, *, max_age_seconds=0.0):
            return {token_id: (0.30, 100.0) for token_id in token_ids}

    store = PaperStore(tmp_path / "goal-fast-lane.json", bank_usd=1000.0)
    store.status = "running"
    clob = Clob()
    result = await run_cycle(
        store,
        Settings(sports_goal_min_ask=0.20),
        AsyncMock(),
        sports_feed=Sports(),
        market_discovery=Discovery(),
        clob_feed=clob,
        check_redeems=False,
        goal_fast_lane=True,
    )

    assert result.trades == 1
    assert result.considered == 1
    assert [position.token_id for position in store.open_positions()] == ["goal-token"]
    assert clob.added == ["goal-token"]
    assert clob.set_called is False
    assert {match["event_slug"] for match in result.watchlist_matches} == {
        "home-away",
    }


def test_run_entries_buys_qualified_candidate(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    candidate = _candidate()
    result = run_entries(store, Settings(), [candidate])

    assert result.trades == 1
    assert result.signals == 1
    assert result.considered == 1
    assert store.open_positions()
    assert store.deployed_usd() == pytest.approx(2.5)
    signals = store.recent_signals(limit=10)
    assert len(signals) == 1
    assert signals[0].qualified is True
    assert signals[0].ask == pytest.approx(0.99)


def test_run_entries_applies_v2_taker_curve_only_when_enabled(tmp_path: Path):
    store = PaperStore(tmp_path / "fees.json", bank_usd=1000.0)
    candidate = _candidate(category="sports", outcome="Over")
    candidate["fees_enabled"] = True

    result = run_entries(store, Settings(), [candidate], ts=123)

    assert result.trades == 1
    # fee = shares * rate * p * (1-p) = notional * rate * (1-p)
    assert store.fees_paid == pytest.approx(round(2.5 * 0.05 * 0.01, 5))
    assert store.open_positions()[0].fees_usd == pytest.approx(store.fees_paid)


def test_goal_confirmed_over_half_market_does_not_wait_for_98c(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    candidate = {
        "market_id": "arsenal-goals",
        "token_id": "goal-yes",
        "outcome": "Yes",
        "title": "Will Arsenal Football Club score over 0.5 goals?",
        "category": "sports",
        "ask": 0.62,
        "ask_size": 100.0,
        "sports_goal_entry": True,
        "external_direction": None,
        "external_return_bps": 0.0,
    }

    result = run_entries(store, Settings(sports_goal_min_ask=0.20), [candidate])

    assert result.trades == 1
    assert store.open_positions()[0].avg_price == pytest.approx(0.62)
    assert store.deployed_usd() == pytest.approx(25.0)


def test_goal_confirmed_allows_only_full_match_totals():
    assert _is_goal_market("Match Totals 0.5", "Over", "Arsenal FC", "2H") is True
    assert _is_goal_market("Match Totals 0.5", "Yes", "Arsenal FC", "2H") is True
    assert _is_goal_market("Arsenal FC Totals 0.5", "Over", "Arsenal FC", "2H") is False
    assert _is_goal_market("Arsenal FC Totals 0.5", "Yes", "Arsenal FC", "2H") is False
    assert _is_goal_market("Arsenal FC Totals 0.5", "Under", "Arsenal FC", "2H") is False
    assert _is_goal_market("Arsenal FC 1H Totals 0.5", "Over", "Arsenal FC", "2H") is False
    assert _is_goal_market("Arsenal FC 2H Totals 0.5", "Over", "Arsenal FC", "2H") is False


def test_goal_confirmed_polymarket_ou_child_allows_over():
    title = "Querétaro FC vs. Tigres de la UANL: O/U 0.5"
    assert _is_goal_market(title, "Over", "Tigres de la UANL", "2H") is True
    assert _is_goal_market(title, "Under", "Tigres de la UANL", "2H") is False


def test_goal_market_uses_newly_locked_lines_for_score_and_scoring_team():
    match = "Vancouver Whitecaps FC vs. Los Angeles FC — Vancouver Whitecaps FC vs. Los Angeles FC: O/U "
    la_total = "Vancouver Whitecaps FC vs. Los Angeles FC — Los Angeles FC Totals O/U "
    vancouver_total = "Vancouver Whitecaps FC vs. Los Angeles FC — Vancouver Whitecaps FC Totals O/U "

    assert _is_goal_market(match + "0.5", "Over", "Los Angeles FC", "2H", "0-1", "Vancouver Whitecaps FC", "Los Angeles FC", "0-0")
    assert not _is_goal_market(match + "1.5", "Over", "Los Angeles FC", "2H", "0-1", "Vancouver Whitecaps FC", "Los Angeles FC", "0-0")
    assert not _is_goal_market(la_total + "0.5", "Over", "Los Angeles FC", "2H", "0-1", "Vancouver Whitecaps FC", "Los Angeles FC", "0-0")

    assert _is_goal_market(match + "1.5", "Over", "Los Angeles FC", "2H", "0-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")
    assert not _is_goal_market(la_total + "1.5", "Over", "Los Angeles FC", "2H", "0-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")
    # Already-locked lower lines stay cold so we do not buy residual 100¢ asks.
    assert not _is_goal_market(la_total + "0.5", "Over", "Los Angeles FC", "2H", "0-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")
    assert not _is_goal_market(match + "0.5", "Over", "Los Angeles FC", "2H", "0-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")
    # Score jump 0-1 -> 0-3 still arms Over 1.5 and Over 2.5 (both newly locked).
    assert _is_goal_market(match + "1.5", "Over", "Los Angeles FC", "2H", "0-3", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")
    assert _is_goal_market(match + "2.5", "Over", "Los Angeles FC", "2H", "0-3", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")
    assert not _is_goal_market(match + "0.5", "Over", "Los Angeles FC", "2H", "0-3", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")
    assert not _is_goal_market(match + "3.5", "Over", "Los Angeles FC", "2H", "0-3", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")

    assert _is_goal_market(match + "2.5", "Over", "Vancouver Whitecaps FC", "2H", "1-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-2")
    assert not _is_goal_market(vancouver_total + "0.5", "Over", "Vancouver Whitecaps FC", "2H", "1-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-2")
    assert not _is_goal_market("Both Teams to Score?", "Yes", "Vancouver Whitecaps FC", "2H", "1-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-2")
    assert not _is_goal_market("Both Teams to Score?", "Yes", "Vancouver Whitecaps FC", "2H", "1-2", "Vancouver Whitecaps FC", "Los Angeles FC", "1-1")
    assert not _is_goal_market("Both Teams to Score?", "Yes", "Vancouver Whitecaps FC", "2H", "0-2", "Vancouver Whitecaps FC", "Los Angeles FC", "0-1")


def test_goal_market_rejects_extra_time_score_changes():
    title = "FerencvÃ¡rosi TC vs. PAOK WF: O/U 4.5"
    for period in ("overtime", "extra_time", "ET", "AET", "penalty_shootout"):
        assert not _is_goal_market(
            title,
            "Over",
            "PAOK WF",
            period,
            "2-3",
            "FerencvÃ¡rosi TC",
            "PAOK WF",
            "2-2",
        )


@pytest.mark.parametrize(
    "title",
    [
        "Both Teams to Score in First Half",
        "Both Teams to Score in Second Half",
        "Both Teams to Score in 1st Half",
        "Both Teams to Score in 2nd Half",
        "Ambos equipos marcan en la primera parte",
        "Ambos equipos marcan en la segunda mitad",
    ],
)
def test_half_specific_btts_is_never_a_goal_entry(title: str):
    assert not _is_goal_market(
        title,
        "Yes",
        "Seattle Sounders FC",
        "2H",
        "1-1",
        "Portland Timbers",
        "Seattle Sounders FC",
    )


def test_full_match_btts_is_disabled_when_only_totals_are_allowed():
    assert not _is_goal_market(
        "Both Teams to Score?",
        "Yes",
        "Seattle Sounders FC",
        "2H",
        "1-1",
        "Portland Timbers",
        "Seattle Sounders FC",
    )


def test_monterrey_goal_never_unlocks_atlas_team_total():
    fixture = "Atlas FC vs. CF Monterrey — Atlas FC vs. CF Monterrey: "

    assert _is_goal_market(
        fixture + "O/U 0.5",
        "Over",
        "CF Monterrey",
        "1H",
        "0-1",
        "Atlas FC",
        "CF Monterrey",
    )
    assert not _is_goal_market(
        fixture + "CF Monterrey O/U 0.5",
        "Over",
        "CF Monterrey",
        "1H",
        "0-1",
        "Atlas FC",
        "CF Monterrey",
    )
    assert not _is_goal_market(
        fixture + "Atlas FC O/U 0.5",
        "Over",
        "CF Monterrey",
        "1H",
        "0-1",
        "Atlas FC",
        "CF Monterrey",
    )
    assert not _is_goal_market(
        fixture + "Both Teams to Score?",
        "Yes",
        "CF Monterrey",
        "1H",
        "0-1",
        "Atlas FC",
        "CF Monterrey",
    )
    assert not _is_goal_market(
        fixture + "Atlas FC 1st Half O/U 0.5",
        "Over",
        "CF Monterrey",
        "1H",
        "0-1",
        "Atlas FC",
        "CF Monterrey",
    )


def test_only_markets_guaranteed_by_the_next_goal_are_prewarmed():
    from snipe_bot.polymarket import MarketCandidate

    snapshot = SportsSnapshot(
        slug="vancouver-la",
        league="soccer",
        home_team="Vancouver Whitecaps FC",
        away_team="Los Angeles FC",
        status="live",
        live=True,
        ended=False,
        score="0-1",
        period="2H",
        elapsed="55:00",
        updated_at=time.monotonic(),
    )

    def candidate(title: str, outcome: str = "Over") -> MarketCandidate:
        return MarketCandidate("m", "t", outcome, title, "s", "vancouver-la", "sports")

    assert _is_next_goal_market(candidate("Match Totals 1.5"), snapshot)
    assert not _is_next_goal_market(candidate("Vancouver Whitecaps FC Totals 0.5"), snapshot)
    assert not _is_next_goal_market(candidate("Los Angeles FC Totals 1.5"), snapshot)
    assert not _is_next_goal_market(candidate("Both Teams to Score?", "Yes"), snapshot)
    assert not _is_next_goal_market(candidate("Match Totals 4.5"), snapshot)
    assert not _is_next_goal_market(candidate("Player to Score", "Yes"), snapshot)


def test_individual_scorer_market_is_never_goal_entry():
    assert not _is_goal_market(
        "Player to Score — Carlos Vela Over 0.5",
        "Yes",
        "Los Angeles FC",
        "2H",
        "0-1",
        "Vancouver Whitecaps FC",
        "Los Angeles FC",
    )


def test_first_team_to_score_is_disabled_when_only_totals_are_allowed():
    assert _is_goal_market("First Team to Score", "Arsenal FC", "Arsenal FC", "2H") is False
    assert _is_goal_market("First Team to Score", "Girona FC", "Arsenal FC", "2H") is False
    assert _is_goal_market("Arsenal FC to score first vs. Girona FC?", "Yes", "Arsenal FC", "2H") is False
    assert _is_goal_market("Girona FC to score first vs. Arsenal FC?", "Yes", "Arsenal FC", "2H") is False
    assert not _is_goal_market(
        "First Team to Score",
        "Atlas FC",
        "Atlas FC",
        "1H",
        "0-1",
        "Atlas FC",
        "CF Monterrey",
    )


def test_run_entries_skips_deploy_cap(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    settings = Settings(max_deploy_usd=25.0, order_usd=25.0)
    store.record_buy(
        market_id="existing",
        token_id="t0",
        outcome="Yes",
        title="Existing",
        category="sports_late",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )

    result = run_entries(store, settings, [_candidate(market_id="m2", token_id="t2")])

    assert result.trades == 0
    assert result.signals == 1
    assert result.skipped_reasons["deploy_cap"] == 1


def test_run_entries_skips_duplicate_position(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Over",
        title="Home FC vs Away FC — O/U 0.5",
        category="sports",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )

    result = run_entries(store, Settings(), [_candidate()])

    assert result.trades == 0
    assert result.signals == 1
    assert result.skipped_reasons["duplicate_position"] == 1


def test_run_entries_skips_insufficient_cash(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=2.0)

    result = run_entries(store, Settings(order_usd=25.0), [_candidate()])

    assert result.trades == 0
    assert result.signals == 1
    assert result.skipped_reasons["insufficient_cash"] == 1


def test_run_entries_skips_below_min_ask(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)

    result = run_entries(store, Settings(), [_candidate(ask=0.97)])

    assert result.trades == 0
    assert result.signals == 0
    assert result.skipped_reasons["below_min_ask"] == 1


def test_run_entries_skips_insufficient_depth(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)

    result = run_entries(store, Settings(), [_candidate(ask_size=2)])

    assert result.trades == 0
    assert result.signals == 0
    assert result.skipped_reasons["insufficient_depth"] == 1


@pytest.mark.asyncio
async def test_run_redeems_closed_positions(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Over",
        title="Home FC vs Away FC — O/U 0.5",
        category="sports",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )
    client = AsyncMock()
    with patch(
        "snipe_bot.strategy.fetch_resolution",
        new=AsyncMock(
            return_value={"closed": True, "payouts": {"Over": 1.0, "Under": 0.0}},
        ),
    ):
        exits = await run_redeems(store, Settings(), client, ts=100)

    assert exits == 1
    assert store.open_positions() == []
    assert store.trade_record()["wins"] == 1


@pytest.mark.asyncio
async def test_run_redeems_backs_off_unresolved_positions(tmp_path: Path):
    store = PaperStore(tmp_path / "redeem-backoff.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Over",
        title="Home FC vs Away FC — O/U 0.5",
        category="sports",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )
    resolver = AsyncMock(return_value={"closed": False, "payouts": {"Over": 0.99, "Under": 0.01}})
    retry_state: dict[str, tuple[int, float]] = {}

    with patch("snipe_bot.strategy.fetch_resolution", new=resolver):
        assert await run_redeems(store, Settings(), AsyncMock(), retry_state=retry_state) == 0
        assert await run_redeems(store, Settings(), AsyncMock(), retry_state=retry_state) == 0

    resolver.assert_awaited_once()
    assert retry_state["m1"][0] == 1


@pytest.mark.asyncio
async def test_run_redeems_caps_exponent_for_long_unresolved_market(tmp_path: Path):
    store = PaperStore(tmp_path / "redeem-long-backoff.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1",
        token_id="t1",
        outcome="Yes",
        title="Long unresolved market",
        category="sports",
        price=0.99,
        notional_usd=25.0,
        ts=1,
    )
    retry_state: dict[str, tuple[int, float]] = {"m1": (10_000, 0.0)}
    with patch(
        "snipe_bot.strategy.fetch_resolution",
        new=AsyncMock(return_value={"closed": False, "payouts": {}}),
    ):
        assert await run_redeems(store, Settings(), AsyncMock(), retry_state=retry_state) == 0

    assert retry_state["m1"][0] == 10_001
    assert retry_state["m1"][1] > 0.0


@pytest.mark.asyncio
async def test_run_cycle_integrates_entries_and_redeems(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.status = "running"
    client = AsyncMock()

    from snipe_bot.polymarket import MarketCandidate

    candidate = MarketCandidate(
        condition_id="m-new",
        token_id="t-new",
        outcome="Yes",
        title="Late sports market",
        slug="late-sports",
        event_slug="late-sports",
        category="sports_late",
    )

    with (
        patch(
            "snipe_bot.strategy.fetch_active_markets",
            new=AsyncMock(return_value=[candidate]),
        ),
        patch(
            "snipe_bot.strategy.fetch_best_asks",
            new=AsyncMock(return_value={"t-new": (0.99, 1000.0)}),
        ),
        patch(
            "snipe_bot.strategy.fetch_resolution",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await run_cycle(store, Settings(), client)

    assert result.considered == 1
    assert result.trades == 1
    assert result.exits == 0
    assert len(store.open_positions()) == 1
