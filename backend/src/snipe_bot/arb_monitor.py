from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from snipe_bot.config import Settings
from snipe_bot.polymarket import MarketCandidate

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
        return None

    kind_hint = "parity" if len(parsed) == 2 else "neg_risk"

    return {
        "class": classification,
        "kind_hint": kind_hint,
        "sum": sum_asks,
        "fees_est": fees_est,
        "edge": edge,
        "outcomes": [{"name": name, "ask": price} for name, price, _ in parsed],
    }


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


def _leg_field(leg: object, name: str, default: str = "") -> str:
    val = getattr(leg, name, None)
    if val is None and isinstance(leg, dict):
        val = leg.get(name, default)
    return str(val or default)


def _event_field(event: object, name: str, default: str = "") -> str:
    val = getattr(event, name, None)
    if val is None and isinstance(event, dict):
        val = event.get(name, default)
    return str(val or default)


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
                token_id = _leg_field(leg, "token_id")
                ask_tuple = asks_by_token.get(token_id)
                if ask_tuple is None:
                    complete = False
                    break
                ask, ask_size = ask_tuple
                legs_payload.append(
                    {
                        "name": _leg_field(leg, "name", "—"),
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
            classification = scored["class"]
            if classification == "ignore":
                continue
            slug_raw = _event_field(event, "slug")
            snapshot = _Snapshot(
                kind=str(event.kind),
                title=str(event.title),
                slug=slug_raw or None,
                sum=float(scored["sum"]),
                fees_est=float(scored["fees_est"]),
                edge=float(scored["edge"]),
                outcomes=list(scored["outcomes"]),
            )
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
