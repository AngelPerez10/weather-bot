# Shadow Underround + Crypto Removal Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Delete the crypto lane entirely and add a shadow-only YES+NO / neg-risk underround monitor with desk UI, without changing sports certainty snipe fills.

**Architecture:** Pure scoring in `arb_monitor.py`; worker runs it on a throttled cadence after the snipe cycle and publishes `arbitrage_monitor` on `/api/state`. Crypto module, flags, universe category, and strategy branches are removed—not disabled.

**Tech Stack:** Python 3.12 + pytest, existing FastAPI worker, React/Vite desk, CLOB ask maps already used by `run_cycle`.

**Spec:** `docs/superpowers/specs/2026-08-04-shadow-underround-crypto-removal-design.md`

## Global Constraints

- Shadow only: zero paper/live arb fills; never call `PaperStore` entry helpers from the monitor.
- Hit: `edge >= 0.005` with depth for `$25` shadow notional on every leg; near_miss: `-0.01 <= edge < 0.005`; else ignore.
- `fees_est = arb_taker_fee_rate * sum` with default `arb_taker_fee_rate = 0.05`.
- `edge = 1.0 - fees_est - sum`.
- Full discovery universe for scans; sports snipe entry/exit unchanged.
- No crypto stubs (`crypto_enabled` must not exist after crypto purge tasks).
- Do NOT git commit unless the user explicitly asks; leave working tree changes.

---

## File map

| Path | Action | Responsibility |
|------|--------|----------------|
| `backend/src/snipe_bot/arb_monitor.py` | Create | Pure scoring helpers + `ArbMonitor` accumulator |
| `backend/tests/test_arb_monitor.py` | Create | Unit tests for scoring + monitor scan/stats |
| `backend/src/snipe_bot/config.py` | Modify | Remove all `crypto_*`; add `arb_*` settings |
| `backend/tests/test_config.py` | Modify | Drop crypto assertions; assert arb defaults |
| `backend/src/snipe_bot/compat_state.py` | Modify | Remove crypto config echoes; merge `arbitrage_monitor` |
| `backend/src/snipe_bot/crypto.py` | Delete | External Binance tape (removed entirely) |
| `backend/tests/test_crypto.py` | Delete | Crypto feed tests |
| `backend/src/snipe_bot/strategy.py` | Modify | Remove crypto imports, helpers, branches, `crypto_feed` param |
| `backend/tests/test_strategy.py` | Modify | Remove crypto-only tests; keep sports snipe green |
| `backend/src/snipe_bot/worker.py` | Modify | Remove crypto feed; wire throttled `ArbMonitor.scan` |
| `backend/tests/test_worker_control.py` | Modify | Adjust mocks if worker ctor changes |
| `backend/src/snipe_bot/universe.py` | Modify | `MarketCategory = sports \| reject`; drop crypto classifier |
| `backend/tests/test_universe.py` | Modify | Crypto titles → `reject` or non-crypto expectations |
| `backend/src/snipe_bot/polymarket.py` | Modify | Remove `crypto_enabled` filters; keep discovery for arb |
| `backend/tests/test_polymarket_parse.py` | Modify | Update crypto_updown fixtures |
| `backend/tests/test_api.py` | Modify | Replace crypto fixture categories with `sports` |
| `backend/tests/test_store.py` | Modify | Use `sports` category in buy fixtures |
| `backend/.env.example` | Modify | Remove crypto env vars; document arb vars |
| `frontend/src/lib/types.ts` | Modify | Align `ArbitrageMonitorStats` with live API |
| `frontend/src/components/ArbMonitorPanel.tsx` | Create | CRT “Underround sombra” block |
| `frontend/src/App.tsx` | Modify | Render panel under `PnlStrip` |
| `frontend/src/lib/marketText.ts` | Modify | Remove crypto-lane comment (Up/Down labels stay for legacy rows) |
| `README.md` | Modify | Note crypto removal + shadow underround monitor |
| `docs/superpowers/specs/2026-07-31-certainty-snipe-paper-design.md` | Modify | Footnote crypto lane removed (optional one-line) |

---

### Task 1: Pure arb scoring (TDD)

**Files:**
- Create: `backend/src/snipe_bot/arb_monitor.py`
- Create: `backend/tests/test_arb_monitor.py`

**Interfaces:**
- Produces:
  - `classify_underround(sum_asks: float, fee_rate: float, *, edge_buffer: float = 0.005, near_miss_slack: float = 0.01) -> Literal["hit", "near_miss", "ignore"]`
  - `estimate_fees(sum_asks: float, fee_rate: float) -> float`
  - `edge_after_fees(sum_asks: float, fee_rate: float) -> float`
  - `legs_support_notional(asks: list[tuple[float, float]], notional_usd: float) -> bool`
  - `score_outcome_set(legs: list[dict[str, Any]], *, fee_rate: float, edge_buffer: float, near_miss_slack: float, notional_usd: float) -> dict[str, Any] | None`

- [ ] **Step 1: Write failing tests**

```python
# backend/tests/test_arb_monitor.py
from __future__ import annotations

import pytest

from snipe_bot.arb_monitor import (
    classify_underround,
    edge_after_fees,
    estimate_fees,
    legs_support_notional,
    score_outcome_set,
)

FEE = 0.05
BUFFER = 0.005
SLACK = 0.01
NOTIONAL = 25.0


def test_estimate_fees_and_edge():
    assert estimate_fees(0.90, FEE) == pytest.approx(0.045)
    assert edge_after_fees(0.90, FEE) == pytest.approx(0.055)


def test_classify_hit_when_edge_meets_buffer():
    # sum=0.90 → edge=0.055
    assert classify_underround(0.90, FEE, edge_buffer=BUFFER, near_miss_slack=SLACK) == "hit"


def test_classify_near_miss_in_band():
    # sum=0.9525 → fees=0.047625 → edge=0.000375
    assert classify_underround(0.9525, FEE, edge_buffer=BUFFER, near_miss_slack=SLACK) == "near_miss"


def test_classify_ignore_when_too_expensive():
    # sum=1.05 → edge negative beyond slack
    assert classify_underround(1.05, FEE, edge_buffer=BUFFER, near_miss_slack=SLACK) == "ignore"


def test_legs_support_notional_requires_depth_on_every_leg():
    # $25 at ask 0.50 needs 50 shares; 49 fails
    assert legs_support_notional([(0.50, 50.0), (0.48, 60.0)], NOTIONAL) is True
    assert legs_support_notional([(0.50, 49.0), (0.48, 60.0)], NOTIONAL) is False


def test_score_outcome_set_hit_with_depth():
    legs = [
        {"name": "Yes", "ask": 0.44, "ask_size": 100.0},
        {"name": "No", "ask": 0.44, "ask_size": 100.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is not None
    assert scored["classification"] == "hit"
    assert scored["sum"] == pytest.approx(0.88)
    assert scored["edge"] == pytest.approx(edge_after_fees(0.88, FEE))
    assert scored["fees_est"] == pytest.approx(estimate_fees(0.88, FEE))


def test_score_outcome_set_depth_failure_is_not_hit():
    legs = [
        {"name": "Yes", "ask": 0.40, "ask_size": 10.0},  # only $4 depth
        {"name": "No", "ask": 0.40, "ask_size": 100.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is not None
    assert scored["classification"] == "near_miss"


def test_score_outcome_set_returns_none_when_ask_missing():
    legs = [{"name": "Yes", "ask": 0.40, "ask_size": 100.0}]
    assert (
        score_outcome_set(
            legs,
            fee_rate=FEE,
            edge_buffer=BUFFER,
            near_miss_slack=SLACK,
            notional_usd=NOTIONAL,
        )
        is None
    )


def test_parity_binary_two_legs():
    legs = [
        {"name": "Yes", "ask": 0.45, "ask_size": 80.0},
        {"name": "No", "ask": 0.45, "ask_size": 80.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is not None
    assert scored["classification"] in {"hit", "near_miss", "ignore"}
    assert len(scored["outcomes"]) == 2


def test_neg_risk_three_or_more_legs():
    legs = [
        {"name": "A", "ask": 0.30, "ask_size": 100.0},
        {"name": "B", "ask": 0.30, "ask_size": 100.0},
        {"name": "C", "ask": 0.30, "ask_size": 100.0},
    ]
    scored = score_outcome_set(
        legs,
        fee_rate=FEE,
        edge_buffer=BUFFER,
        near_miss_slack=SLACK,
        notional_usd=NOTIONAL,
    )
    assert scored is not None
    assert scored["sum"] == pytest.approx(0.90)
    assert scored["classification"] == "hit"
    assert len(scored["outcomes"]) == 3
```

- [ ] **Step 2: Run tests — expect FAIL (module missing)**

Run: `cd backend && pytest tests/test_arb_monitor.py -v`  
Expected: `ModuleNotFoundError: No module named 'snipe_bot.arb_monitor'`

- [ ] **Step 3: Implement pure scoring**

```python
# backend/src/snipe_bot/arb_monitor.py
from __future__ import annotations

from typing import Any, Literal

Classification = Literal["hit", "near_miss", "ignore"]


def estimate_fees(sum_asks: float, fee_rate: float) -> float:
    return fee_rate * sum_asks


def edge_after_fees(sum_asks: float, fee_rate: float) -> float:
    return 1.0 - estimate_fees(sum_asks, fee_rate) - sum_asks


def classify_underround(
    sum_asks: float,
    fee_rate: float,
    *,
    edge_buffer: float = 0.005,
    near_miss_slack: float = 0.01,
) -> Classification:
    edge = edge_after_fees(sum_asks, fee_rate)
    if edge >= edge_buffer:
        return "hit"
    if edge >= -near_miss_slack:
        return "near_miss"
    return "ignore"


def legs_support_notional(asks: list[tuple[float, float]], notional_usd: float) -> bool:
    for price, size in asks:
        if price <= 0.0 or size <= 0.0:
            return False
        if price * size + 1e-9 < notional_usd:
            return False
    return True


def score_outcome_set(
    legs: list[dict[str, Any]],
    *,
    fee_rate: float,
    edge_buffer: float,
    near_miss_slack: float,
    notional_usd: float,
) -> dict[str, Any] | None:
    parsed: list[tuple[str, float, float]] = []
    for leg in legs:
        ask = leg.get("ask")
        if ask is None:
            return None
        try:
            price = float(ask)
            size = float(leg.get("ask_size") or 0.0)
        except (TypeError, ValueError):
            return None
        if price <= 0.0:
            return None
        parsed.append((str(leg.get("name") or "—"), price, size))

    if len(parsed) < 2:
        return None

    sum_asks = sum(price for _, price, _ in parsed)
    fees_est = estimate_fees(sum_asks, fee_rate)
    edge = edge_after_fees(sum_asks, fee_rate)
    classification = classify_underround(
        sum_asks,
        fee_rate,
        edge_buffer=edge_buffer,
        near_miss_slack=near_miss_slack,
    )
    depth_ok = legs_support_notional([(price, size) for _, price, size in parsed], notional_usd)
    if classification == "hit" and not depth_ok:
        classification = "near_miss"

    return {
        "classification": classification,
        "sum": sum_asks,
        "fees_est": fees_est,
        "edge": edge,
        "outcomes": [{"name": name, "ask": price} for name, price, _ in parsed],
    }
```

- [ ] **Step 4: Run tests — expect PASS**

Run: `cd backend && pytest tests/test_arb_monitor.py -v`  
Expected: all tests PASS

- [ ] **Step 5: Skip commit** (global constraint: no commit unless user asks)

---

### Task 2: ArbMonitor accumulator

**Files:**
- Modify: `backend/src/snipe_bot/arb_monitor.py`
- Modify: `backend/tests/test_arb_monitor.py`

**Interfaces:**
- Consumes: Task 1 scoring helpers
- Produces:
  - `ArbMonitor(settings: Settings)` with `scan(events: list[ArbScanEvent], asks_by_token: dict[str, tuple[float, float]]) -> None`
  - `ArbMonitor.stats() -> dict[str, Any]` matching API fields:
    `enabled`, `scans`, `parity_hits`, `parity_near_miss`, `neg_risk_hits`, `neg_risk_near_miss`, `best_edge_seen`, `best_last_scan`, `near_miss_last_scan`, `last_scan_ts`, `exhaustive_events_last_scan`, `positive_events_last_scan`, `positive_event_scans`

- [ ] **Step 1: Add failing monitor tests**

Append to `backend/tests/test_arb_monitor.py`:

```python
from dataclasses import dataclass

from snipe_bot.arb_monitor import ArbMonitor
from snipe_bot.config import Settings


@dataclass
class FakeBinary:
    kind: str  # "parity" | "neg_risk"
    title: str
    slug: str
    legs: list[dict]


def test_arb_monitor_counts_parity_hit():
    settings = Settings(
        arb_monitor_enabled=True,
        arb_taker_fee_rate=0.05,
        arb_edge_buffer=0.005,
        arb_near_miss_slack=0.01,
        arb_shadow_notional_usd=25.0,
    )
    monitor = ArbMonitor(settings)
    events = [
        FakeBinary(
            kind="parity",
            title="Test binary",
            slug="test-binary",
            legs=[
                {"token_id": "t-yes", "name": "Yes", "ask": 0.44, "ask_size": 100.0},
                {"token_id": "t-no", "name": "No", "ask": 0.44, "ask_size": 100.0},
            ],
        )
    ]
    asks = {"t-yes": (0.44, 100.0), "t-no": (0.44, 100.0)}
    monitor.scan(events, asks)
    stats = monitor.stats()
    assert stats["scans"] == 1
    assert stats["parity_hits"] == 1
    assert stats["neg_risk_hits"] == 0
    assert stats["positive_events_last_scan"] == 1
    assert stats["positive_event_scans"] == 1
    assert stats["best_last_scan"]["kind"] == "parity"
    assert stats["best_last_scan"]["edge"] > 0.005


def test_arb_monitor_counts_neg_risk_near_miss():
    settings = Settings()
    monitor = ArbMonitor(settings)
    events = [
        FakeBinary(
            kind="neg_risk",
            title="Three-way",
            slug="three-way",
            legs=[
                {"token_id": "a", "name": "A", "ask": 0.34, "ask_size": 100.0},
                {"token_id": "b", "name": "B", "ask": 0.34, "ask_size": 100.0},
                {"token_id": "c", "name": "C", "ask": 0.34, "ask_size": 100.0},
            ],
        )
    ]
    asks = {"a": (0.34, 100.0), "b": (0.34, 100.0), "c": (0.34, 100.0)}
    monitor.scan(events, asks)
    stats = monitor.stats()
    assert stats["neg_risk_near_miss"] == 1
    assert stats["near_miss_last_scan"]["kind"] == "neg_risk"
```

- [ ] **Step 2: Run tests — expect FAIL**

Run: `cd backend && pytest tests/test_arb_monitor.py::test_arb_monitor_counts_parity_hit -v`  
Expected: `ImportError` or `AttributeError: ArbMonitor`

- [ ] **Step 3: Implement `ArbMonitor`**

Add to `backend/src/snipe_bot/arb_monitor.py`:

```python
import time
from dataclasses import dataclass
from typing import Protocol

from snipe_bot.config import Settings


class ArbScanLeg(Protocol):
    token_id: str
    name: str


class ArbScanEvent(Protocol):
    kind: str
    title: str
    slug: str
    legs: list[ArbScanLeg]


@dataclass
class _Snapshot:
    kind: str
    title: str
    slug: str | None
    sum: float
    fees_est: float
    edge: float
    outcomes: list[dict[str, float | str]]

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "title": self.title,
            "slug": self.slug,
            "sum": self.sum,
            "fees_est": self.fees_est,
            "edge": self.edge,
            "outcomes": self.outcomes,
        }


class ArbMonitor:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._scans = 0
        self._parity_hits = 0
        self._parity_near_miss = 0
        self._neg_risk_hits = 0
        self._neg_risk_near_miss = 0
        self._best_edge_seen = 0.0
        self._best_last_scan: _Snapshot | None = None
        self._near_miss_last_scan: _Snapshot | None = None
        self._last_scan_ts = 0
        self._exhaustive_events_last_scan = 0
        self._positive_events_last_scan = 0
        self._positive_event_scans = 0

    def scan(self, events: list[ArbScanEvent], asks_by_token: dict[str, tuple[float, float]]) -> None:
        if not self._settings.arb_monitor_enabled:
            return

        self._scans += 1
        fee_rate = self._settings.arb_taker_fee_rate
        buffer = self._settings.arb_edge_buffer
        slack = self._settings.arb_near_miss_slack
        notional = self._settings.arb_shadow_notional_usd

        best_hit: _Snapshot | None = None
        best_near: _Snapshot | None = None
        hits_this_scan = 0
        classified = 0

        for event in events:
            legs_payload: list[dict[str, object]] = []
            complete = True
            for leg in event.legs:
                token_id = str(getattr(leg, "token_id", "") or leg.get("token_id", ""))
                ask_tuple = asks_by_token.get(token_id)
                if ask_tuple is None:
                    complete = False
                    break
                ask, ask_size = ask_tuple
                legs_payload.append(
                    {
                        "name": str(getattr(leg, "name", "") or leg.get("name", "—")),
                        "ask": ask,
                        "ask_size": ask_size,
                    }
                )
            if not complete:
                continue

            scored = score_outcome_set(
                legs_payload,
                fee_rate=fee_rate,
                edge_buffer=buffer,
                near_miss_slack=slack,
                notional_usd=notional,
            )
            if scored is None:
                continue

            classified += 1
            snapshot = _Snapshot(
                kind=str(event.kind),
                title=str(event.title),
                slug=str(getattr(event, "slug", "") or event.get("slug", "")) or None,
                sum=float(scored["sum"]),
                fees_est=float(scored["fees_est"]),
                edge=float(scored["edge"]),
                outcomes=list(scored["outcomes"]),
            )
            classification = scored["classification"]
            if classification == "hit":
                hits_this_scan += 1
                if event.kind == "parity":
                    self._parity_hits += 1
                else:
                    self._neg_risk_hits += 1
                if snapshot.edge > self._best_edge_seen:
                    self._best_edge_seen = snapshot.edge
                if best_hit is None or snapshot.edge > best_hit.edge:
                    best_hit = snapshot
            elif classification == "near_miss":
                if event.kind == "parity":
                    self._parity_near_miss += 1
                else:
                    self._neg_risk_near_miss += 1
                if best_near is None or snapshot.edge > best_near.edge:
                    best_near = snapshot

        self._exhaustive_events_last_scan = classified
        self._positive_events_last_scan = hits_this_scan
        if hits_this_scan:
            self._positive_event_scans += 1
        self._best_last_scan = best_hit
        self._near_miss_last_scan = best_near
        self._last_scan_ts = int(time.time())

    def stats(self) -> dict[str, object]:
        return {
            "enabled": self._settings.arb_monitor_enabled,
            "scans": self._scans,
            "parity_hits": self._parity_hits,
            "parity_near_miss": self._parity_near_miss,
            "neg_risk_hits": self._neg_risk_hits,
            "neg_risk_near_miss": self._neg_risk_near_miss,
            "best_edge_seen": self._best_edge_seen,
            "best_last_scan": self._best_last_scan.as_dict() if self._best_last_scan else None,
            "near_miss_last_scan": self._near_miss_last_scan.as_dict() if self._near_miss_last_scan else None,
            "last_scan_ts": self._last_scan_ts,
            "exhaustive_events_last_scan": self._exhaustive_events_last_scan,
            "positive_events_last_scan": self._positive_events_last_scan,
            "positive_event_scans": self._positive_event_scans,
        }
```

Also add a helper (same file) to build scan events from discovery candidates — implementers will call this from the worker in Task 6:

```python
from collections import defaultdict

from snipe_bot.polymarket import MarketCandidate


def build_scan_events(candidates: list[MarketCandidate]) -> list[dict[str, object]]:
    """Group candidates into parity (2-leg condition) and neg_risk (≥3 event outcomes)."""
    by_condition: dict[str, list[MarketCandidate]] = defaultdict(list)
    by_event: dict[str, list[MarketCandidate]] = defaultdict(list)
    for candidate in candidates:
        by_condition[candidate.condition_id].append(candidate)
        event_key = candidate.event_slug or candidate.slug or candidate.title
        by_event[event_key].append(candidate)

    events: list[dict[str, object]] = []
    seen_conditions: set[str] = set()
    for condition_id, legs in by_condition.items():
        if len(legs) != 2:
            continue
        seen_conditions.add(condition_id)
        rep = legs[0]
        events.append(
            {
                "kind": "parity",
                "title": rep.title,
                "slug": rep.slug,
                "legs": [
                    {"token_id": leg.token_id, "name": leg.outcome}
                    for leg in legs
                ],
            }
        )

    for event_key, legs in by_event.items():
        unique = {(c.condition_id, c.token_id): c for c in legs}
        leg_list = list(unique.values())
        if len(leg_list) < 3:
            continue
        # Skip if this is just the two legs of a binary already counted as parity
        if len(leg_list) == 2:
            continue
        rep = max(leg_list, key=lambda c: len(c.title))
        events.append(
            {
                "kind": "neg_risk",
                "title": rep.title,
                "slug": rep.event_slug or rep.slug,
                "legs": [
                    {"token_id": leg.token_id, "name": leg.outcome}
                    for leg in leg_list
                ],
            }
        )
    return events
```

Add unit test for `build_scan_events` in `test_arb_monitor.py` using `MarketCandidate` fixtures (binary → parity, 3-outcome event → neg_risk).

- [ ] **Step 4: Run full arb monitor test file — expect PASS**

Run: `cd backend && pytest tests/test_arb_monitor.py -v`

- [ ] **Step 5: Skip commit**

---

### Task 3: Config — remove crypto_*, add arb_*

**Files:**
- Modify: `backend/src/snipe_bot/config.py`
- Modify: `backend/tests/test_config.py`
- Modify: `backend/src/snipe_bot/compat_state.py`
- Modify: `backend/.env.example`

**Interfaces:**
- Produces settings (defaults from spec):
  - `arb_monitor_enabled: bool = True`
  - `arb_taker_fee_rate: float = 0.05`
  - `arb_edge_buffer: float = 0.005`
  - `arb_near_miss_slack: float = 0.01`
  - `arb_shadow_notional_usd: float = 25.0`
  - `arb_scan_every_sec: float = 2.5`
- Removes **all** fields whose names start with `crypto_` (including `crypto_feed_url`, `crypto_external_*`, etc.)

- [ ] **Step 1: Update failing config test**

Replace crypto assertions in `backend/tests/test_config.py`:

```python
def test_arb_monitor_defaults():
    s = Settings()
    assert s.arb_monitor_enabled is True
    assert s.arb_taker_fee_rate == 0.05
    assert s.arb_edge_buffer == 0.005
    assert s.arb_near_miss_slack == 0.01
    assert s.arb_shadow_notional_usd == 25.0
    assert s.arb_scan_every_sec == 2.5


def test_no_crypto_settings_remain():
    assert not any(name.startswith("crypto_") for name in Settings.model_fields)
```

Remove `test_defaults` lines referencing `crypto_enabled`, `crypto_taker_fee_rate`, etc.

- [ ] **Step 2: Run test — expect FAIL**

Run: `cd backend && pytest tests/test_config.py -v`

- [ ] **Step 3: Edit `config.py`**

Delete lines 29–38, 127–135 (all `crypto_*` fields). Insert after `sports_taker_fee_rate`:

```python
    arb_monitor_enabled: bool = True
    arb_taker_fee_rate: float = 0.05
    arb_edge_buffer: float = 0.005
    arb_near_miss_slack: float = 0.01
    arb_shadow_notional_usd: float = 25.0
    arb_scan_every_sec: float = 2.5
```

- [ ] **Step 4: Edit `compat_state.py` `_settings_config`**

Remove all `crypto_*` keys. Add:

```python
        "arb_monitor_enabled": settings.arb_monitor_enabled,
        "arb_taker_fee_rate": settings.arb_taker_fee_rate,
        "arb_edge_buffer": settings.arb_edge_buffer,
        "arb_near_miss_slack": settings.arb_near_miss_slack,
        "arb_shadow_notional_usd": settings.arb_shadow_notional_usd,
        "arb_scan_every_sec": settings.arb_scan_every_sec,
```

- [ ] **Step 5: Update `.env.example`**

Remove `SNIPE_CRYPTO_*` lines. Add:

```
SNIPE_ARB_MONITOR_ENABLED=true
SNIPE_ARB_TAKER_FEE_RATE=0.05
SNIPE_ARB_EDGE_BUFFER=0.005
SNIPE_ARB_NEAR_MISS_SLACK=0.01
SNIPE_ARB_SHADOW_NOTIONAL_USD=25
SNIPE_ARB_SCAN_EVERY_SEC=2.5
```

- [ ] **Step 6: Run config tests — expect PASS**

Run: `cd backend && pytest tests/test_config.py -v`

- [ ] **Step 7: Skip commit**

---

### Task 4: Delete crypto module and strategy branches

**Files:**
- Delete: `backend/src/snipe_bot/crypto.py`
- Delete: `backend/tests/test_crypto.py`
- Modify: `backend/src/snipe_bot/strategy.py`
- Modify: `backend/tests/test_strategy.py`
- Modify: `backend/src/snipe_bot/worker.py` (crypto feed wiring only in this task; full arb wiring is Task 6)

**Interfaces:**
- `run_cycle(...)` signature drops `crypto_feed` parameter entirely
- Remove from `strategy.py`: import `CryptoPriceFeed`, `_crypto_is_final`, `_crypto_should_warm`, skip reasons `crypto_*`, all `crypto_updown` branches, crypto fee rate branch in taker fee helper

- [ ] **Step 1: Delete crypto files**

```bash
rm backend/src/snipe_bot/crypto.py backend/tests/test_crypto.py
```

- [ ] **Step 2: Strip crypto from `strategy.py`**

- Remove `from snipe_bot.crypto import CryptoPriceFeed`
- Remove `_crypto_is_final`, `_crypto_should_warm` functions
- Remove `crypto_not_final`, `crypto_external_disagrees`, `crypto_external_unconfirmed`, `crypto_market_balanced` from `SKIP_REASONS`
- In `run_cycle`: delete `crypto_feed` parameter; delete `if not settings.crypto_enabled: candidates = [...]` filter block; delete crypto warm/final temporal checks; delete external direction block; delete balanced-market check for crypto
- In fee rate helper: use only sports/discovery rates (remove `crypto_taker_fee_rate` branch)
- In `run_entries` call sites inside `run_cycle`, stop passing `crypto_feed`

- [ ] **Step 3: Strip crypto from `worker.py` (partial)**

- Remove `from snipe_bot.crypto import CryptoPriceFeed`
- Remove `self._crypto_feed` construction, `start()`, `stop()`, and argument passed to `run_cycle`

- [ ] **Step 4: Prune `test_strategy.py`**

Delete tests:
- `test_crypto_entry_is_only_allowed_in_final_window`
- `test_crypto_book_is_warmed_before_final_window`
- `test_crypto_rejects_non_5_or_15_minute_window`
- `test_run_entries_skips_balanced_crypto_market`
- `test_run_entries_requires_external_crypto_confirmation`
- `test_run_entries_accepts_weak_matching_external_crypto_move`
- `test_run_entries_rejects_strong_external_crypto_contradiction`
- `test_run_entries_accepts_weak_external_crypto_contradiction`
- Crypto portions of `test_goal_fast_lane_skips_crypto_and_unrelated_work` (keep sports goal assertions; remove crypto candidate)

Remove imports of `_crypto_is_final`, `_crypto_should_warm`.

Change default `_candidate(...)` helper `category` from `crypto_updown` to `sports`.

- [ ] **Step 5: Run strategy + worker tests**

Run: `cd backend && pytest tests/test_strategy.py tests/test_worker_control.py -v`  
Expected: PASS (fix any remaining `crypto_feed` kwargs)

- [ ] **Step 6: Grep guard — no crypto module references**

Run: `cd backend && rg "crypto_enabled|CryptoPriceFeed|crypto_updown|snipe_bot\.crypto" src tests`  
Expected: only hits in files slated for Task 5 (universe) or historical comments you are about to fix

- [ ] **Step 7: Skip commit**

---

### Task 5: Universe drop crypto_updown

**Files:**
- Modify: `backend/src/snipe_bot/universe.py`
- Modify: `backend/tests/test_universe.py`
- Modify: `backend/src/snipe_bot/polymarket.py`
- Modify: `backend/tests/test_polymarket_parse.py`

**Interfaces:**
- `MarketCategory = Literal["sports", "reject"]`
- `classify_market("Bitcoin Up or Down", ...)` → `"reject"` (crypto lane gone; titles no longer routed to snipe)

- [ ] **Step 1: Update universe tests**

Replace `test_crypto_up_or_down` and `test_supported_crypto_updown_assets` with:

```python
def test_crypto_updown_titles_are_rejected():
    assert classify_market(
        "Bitcoin Up or Down - 5 min",
        "btc-updown",
        "btc-updown",
    ) == "reject"


def test_supported_crypto_assets_updown_rejected():
    for asset in ("Bitcoin", "Ethereum", "Solana", "XRP"):
        assert classify_market(f"{asset} Up or Down", asset.casefold() + "-updown", asset.casefold()) == "reject"
```

- [ ] **Step 2: Run universe tests — expect FAIL**

Run: `cd backend && pytest tests/test_universe.py -v`

- [ ] **Step 3: Edit `universe.py`**

- Change `MarketCategory = Literal["sports", "reject"]`
- Remove `_CRYPTO_KEYWORDS` tuple and the block returning `"crypto_updown"`

- [ ] **Step 4: Edit `polymarket.py`**

- Remove `if not settings.crypto_enabled:` filters in `fetch_active_markets`, `MarketDiscovery`, and any `market_to_candidates` paths
- Update comments that mention crypto windows as active lane

- [ ] **Step 5: Fix `test_polymarket_parse.py`**

- Change `test_market_to_candidates_crypto_updown` to expect `reject` or empty candidates (match new classifier behavior)
- Remove `crypto_enabled=True` from discovery tests

- [ ] **Step 6: Run universe + polymarket tests**

Run: `cd backend && pytest tests/test_universe.py tests/test_polymarket_parse.py -v`

- [ ] **Step 7: Skip commit**

---

### Task 6: Wire monitor into worker + /api/state

**Files:**
- Modify: `backend/src/snipe_bot/worker.py`
- Modify: `backend/src/snipe_bot/compat_state.py`
- Modify: `backend/tests/test_api.py`
- Modify: `backend/tests/test_arb_monitor.py` (optional integration-style test)

**Interfaces:**
- `Worker.arbitrage_monitor_stats() -> dict[str, object]` delegates to `ArbMonitor.stats()`
- `build_state(...)` includes `"arbitrage_monitor": worker.arbitrage_monitor_stats()`

- [ ] **Step 1: Add API test expectation**

In `backend/tests/test_api.py`, after fetching `/api/state`:

```python
def test_state_includes_arbitrage_monitor(client):
    response = client.get("/api/state")
    assert response.status_code == 200
    payload = response.json()
    arb = payload["arbitrage_monitor"]
    assert arb["enabled"] is True
    assert arb["scans"] >= 0
    assert "parity_hits" in arb
    assert "neg_risk_hits" in arb
    assert "best_last_scan" in arb
```

- [ ] **Step 2: Run test — expect FAIL** (field missing)

Run: `cd backend && pytest tests/test_api.py::test_state_includes_arbitrage_monitor -v`

- [ ] **Step 3: Wire `Worker`**

In `worker.py`:

```python
from snipe_bot.arb_monitor import ArbMonitor, build_scan_events
from snipe_bot.polymarket import fetch_best_asks

# __init__:
self._arb_monitor = ArbMonitor(settings)
self._next_arb_scan_at = 0.0

def arbitrage_monitor_stats(self) -> dict[str, object]:
    return self._arb_monitor.stats()

async def _maybe_run_arb_scan(self, client: httpx.AsyncClient) -> None:
    if self.store.status != "running" or not self.settings.arb_monitor_enabled:
        return
    now = time.perf_counter()
    if now < self._next_arb_scan_at:
        return
    self._next_arb_scan_at = now + self.settings.arb_scan_every_sec
    discovery = self._market_discovery
    if discovery is None:
        return
    candidates = list(discovery._candidates)  # use cached full universe; do not block on Gamma refresh
    if not candidates:
        return
    events = build_scan_events(candidates)
    token_ids = {
        str(leg["token_id"])
        for event in events
        for leg in event["legs"]
    }
    asks_by_token: dict[str, tuple[float, float]] = {}
    if self._clob_feed is not None:
        for token_id in token_ids:
            cached = self._clob_feed.best_ask(token_id)
            if cached is not None:
                asks_by_token[token_id] = cached
    missing = [tid for tid in token_ids if tid not in asks_by_token]
    if missing:
        asks_by_token.update(await fetch_best_asks(client, missing, self.settings))
    self._arb_monitor.scan(events, asks_by_token)
```

Call `await self._maybe_run_arb_scan(client)` at the **end** of each `_loop` iteration, after `_last_cycle` is assigned and before `_wait_for_goal_trigger` — lower priority than snipe, throttled by `arb_scan_every_sec`.

- [ ] **Step 4: Expose in `compat_state.build_state`**

```python
        "arbitrage_monitor": worker.arbitrage_monitor_stats(),
```

Insert near other monitor stubs (after `rival_monitor`).

- [ ] **Step 5: Run API + arb tests**

Run: `cd backend && pytest tests/test_api.py tests/test_arb_monitor.py -v`

- [ ] **Step 6: Skip commit**

---

### Task 7: Frontend ArbMonitorPanel under PnlStrip

**Files:**
- Create: `frontend/src/components/ArbMonitorPanel.tsx`
- Modify: `frontend/src/lib/types.ts`
- Modify: `frontend/src/App.tsx`

**Interfaces:**
- Consumes: `bot.state?.arbitrage_monitor` (`ArbitrageMonitorStats`)
- UI copy (Spanish): title **“Underround sombra”**; chips **YES+NO** / **MULTI**; four counters; meta line for best title; no trade CTAs

- [ ] **Step 1: Align TypeScript types**

Replace `ArbitrageMonitorStats` in `frontend/src/lib/types.ts`:

```typescript
export interface ArbOutcomeSnapshot {
  name: string;
  ask: number;
}

export interface ArbScanSnapshot {
  kind: "parity" | "neg_risk";
  title: string;
  slug?: string | null;
  sum: number;
  fees_est: number;
  edge: number;
  outcomes: ArbOutcomeSnapshot[];
}

export interface ArbitrageMonitorStats {
  enabled: boolean;
  scans: number;
  parity_hits: number;
  parity_near_miss: number;
  neg_risk_hits: number;
  neg_risk_near_miss: number;
  best_edge_seen: number;
  best_last_scan: ArbScanSnapshot | null;
  near_miss_last_scan: ArbScanSnapshot | null;
  last_scan_ts: number;
  exhaustive_events_last_scan: number;
  positive_events_last_scan: number;
  positive_event_scans: number;
}
```

- [ ] **Step 2: Create panel component**

```tsx
// frontend/src/components/ArbMonitorPanel.tsx
import type { ArbitrageMonitorStats, BotState } from "@/lib/types";
import { IconBadge } from "@/components/IconBadge";
import { Layers, ScanLine } from "lucide-react";

function pct(edge: number): string {
  return `${(edge * 100).toFixed(2)}%`;
}

export function ArbMonitorPanel({ state }: { state: BotState | null }) {
  const arb: ArbitrageMonitorStats | undefined = state?.arbitrage_monitor;
  const best = arb?.best_last_scan;
  const edgeTone =
    (arb?.best_edge_seen ?? 0) > 0
      ? "text-edge dark:text-edge-dark"
      : "text-muted dark:text-muted-inv";

  return (
    <section
      className="station-panel motion-safe:animate-rise relative overflow-hidden px-4 py-4 sm:px-5 sm:py-5"
      style={{ animationDelay: "90ms" }}
      aria-label="Monitor de underround sombra"
    >
      <div className="pointer-events-none absolute inset-0 opacity-[0.07] motion-safe:animate-scan bg-[linear-gradient(transparent_0%,rgba(255,255,255,0.35)_50%,transparent_100%)] dark:opacity-[0.05]" />
      <div className="relative flex flex-wrap items-start justify-between gap-3">
        <div className="flex items-center gap-2">
          <IconBadge icon={ScanLine} />
          <div>
            <p className="label-mono m-0">Underround sombra</p>
            <p className="plain m-0 mt-1 text-sm text-muted dark:text-muted-inv">
              Solo lectura · sin fills
            </p>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <span className="label-mono rounded border border-ink/15 px-2 py-1 text-xs dark:border-white/15">
            YES+NO
          </span>
          <span className="label-mono rounded border border-ink/15 px-2 py-1 text-xs dark:border-white/15">
            MULTI
          </span>
        </div>
      </div>

      <div className="relative mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        {[
          { label: "Hits YES+NO", value: arb?.parity_hits ?? 0 },
          { label: "Cerca YES+NO", value: arb?.parity_near_miss ?? 0 },
          { label: "Hits MULTI", value: arb?.neg_risk_hits ?? 0 },
          { label: "Cerca MULTI", value: arb?.neg_risk_near_miss ?? 0 },
        ].map((cell) => (
          <div key={cell.label} className="min-w-0 border border-ink/10 px-3 py-3 dark:border-white/10">
            <p className="label-mono m-0 text-xs">{cell.label}</p>
            <p className="font-tape m-0 mt-1 text-2xl tabular-nums">{cell.value}</p>
          </div>
        ))}
      </div>

      <div className="relative mt-4 flex flex-wrap items-end justify-between gap-3 border-t border-ink/10 pt-3 dark:border-white/10">
        <div className="min-w-0">
          <p className="label-mono m-0 text-xs">Mejor borde visto</p>
          <p className={`font-tape m-0 mt-1 text-3xl tabular-nums ${edgeTone}`}>
            {arb ? pct(arb.best_edge_seen) : "—"}
          </p>
          <p className="plain m-0 mt-2 truncate text-sm">
            {best?.title ?? "Sin hit en el último barrido"}
          </p>
        </div>
        <div className="flex items-center gap-2 text-sm text-muted dark:text-muted-inv">
          <IconBadge icon={Layers} />
          <span>
            {arb?.scans ?? 0} barridos · {arb?.positive_event_scans ?? 0} con hit
          </span>
        </div>
      </div>
    </section>
  );
}
```

- [ ] **Step 3: Mount in `App.tsx`**

```tsx
import { ArbMonitorPanel } from "@/components/ArbMonitorPanel";

// inside layout, immediately after <PnlStrip state={bot.state} />:
<ArbMonitorPanel state={bot.state} />
```

- [ ] **Step 4: Typecheck**

Run: `cd frontend && pnpm exec tsc --noEmit`

- [ ] **Step 5: Skip commit**

---

### Task 8: Docs + full regression

**Files:**
- Modify: `README.md`
- Modify: `frontend/src/lib/marketText.ts` (comment only)
- Modify: `backend/tests/test_store.py`, `backend/tests/test_api.py` (replace lingering `crypto_updown` categories with `sports` where needed)

- [ ] **Step 1: README**

Add a short section:
- Crypto Up/Down lane **removed**; sports certainty snipe remains the only executable strategy.
- Shadow **Underround sombra** monitor scans full discovery; no paper fills.
- Document `SNIPE_ARB_*` env vars.

- [ ] **Step 2: Clean test fixtures**

Replace `category="crypto_updown"` with `category="sports"` in `test_store.py` and any remaining API tests unless explicitly testing rejection.

- [ ] **Step 3: Final grep — zero crypto settings**

Run: `cd backend && rg "crypto_enabled|crypto_taker|CryptoPriceFeed|crypto_updown" src tests`  
Expected: **no matches** in `src/`; tests may mention `crypto_updown` only in universe rejection tests if desired

- [ ] **Step 4: Full backend regression**

Run: `cd backend && pytest -q`  
Expected: all tests PASS

- [ ] **Step 5: Frontend build smoke**

Run: `cd frontend && pnpm run build`  
Expected: success

- [ ] **Step 6: Manual smoke (optional)**

1. Start backend: `cd backend && python -m snipe_bot`
2. Start frontend: `cd frontend && pnpm dev`
3. Confirm desk shows **Underround sombra** under PnL strip; `/api/state` returns live counters incrementing `scans`.

- [ ] **Step 7: Skip commit**

---

## Self-review checklist

| Spec requirement | Task |
|------------------|------|
| Crypto deleted, not disabled | Tasks 3–5, 8 |
| Shadow-only arb, no PaperStore fills | Tasks 1–2, 6 (monitor never imports store entry helpers) |
| Hit / near_miss / ignore rules | Task 1 |
| Parity + neg-risk lanes | Tasks 1–2, 6 |
| Full discovery universe | Task 6 (`build_scan_events` on discovery cache) |
| `/api/state.arbitrage_monitor` | Task 6 |
| Desk panel “Underround sombra” | Task 7 |
| Sports snipe unchanged | Tasks 4–6 (no edits to goal entry sizing logic beyond crypto removal) |
