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


def estimate_dynamic_fee(price: float, fee_rate: float) -> float:
    """Return Polymarket's taker fee for one share at ``price``."""

    return fee_rate * price * (1.0 - price)


def edge_after_fees(sum_asks: float, fee_rate: float) -> float:
    return 1.0 - estimate_fees(sum_asks, fee_rate) - sum_asks


def classify_edge(
    edge: float,
    *,
    edge_buffer: float = 0.005,
    near_miss_slack: float = 0.01,
) -> Classification:
    if edge >= edge_buffer:
        return "hit"
    if edge >= -near_miss_slack:
        return "near_miss"
    return "ignore"


def classify_underround(
    sum_asks: float,
    fee_rate: float,
    *,
    edge_buffer: float = 0.005,
    near_miss_slack: float = 0.01,
) -> Classification:
    edge = edge_after_fees(sum_asks, fee_rate)
    return classify_edge(
        edge,
        edge_buffer=edge_buffer,
        near_miss_slack=near_miss_slack,
    )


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
    parsed: list[tuple[str, float, float, float]] = []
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
        fees_enabled = bool(leg.get("fees_enabled", True))
        try:
            leg_fee_rate = float(leg.get("fee_rate", fee_rate)) if fees_enabled else 0.0
        except (TypeError, ValueError):
            leg_fee_rate = fee_rate if fees_enabled else 0.0
        parsed.append(
            (str(leg.get("name") or "—"), price, size, max(0.0, leg_fee_rate))
        )

    if len(parsed) < 2:
        return None

    sum_asks = sum(price for _, price, _, _ in parsed)
    fees_est = sum(
        estimate_dynamic_fee(price, leg_fee_rate)
        for _, price, _, leg_fee_rate in parsed
    )
    edge = 1.0 - fees_est - sum_asks
    classification = classify_edge(
        edge,
        edge_buffer=edge_buffer,
        near_miss_slack=near_miss_slack,
    )
    package_cost_per_share = sum_asks + fees_est
    package_shares = (
        notional_usd / package_cost_per_share
        if package_cost_per_share > 0.0
        else 0.0
    )
    # Arbitrage requires equal shares of every complementary outcome. The
    # configured notional is the whole package budget, not $25 independently
    # on each leg.
    depth_ok = package_shares > 0.0 and all(
        size + 1e-9 >= package_shares
        for _, _, size, _ in parsed
    )
    if classification == "hit" and not depth_ok:
        return None

    kind_hint = "parity" if len(parsed) == 2 else "neg_risk"

    return {
        "class": classification,
        "kind_hint": kind_hint,
        "sum": sum_asks,
        "fees_est": fees_est,
        "edge": edge,
        "package_shares": package_shares,
        "package_cost_per_share": package_cost_per_share,
        "outcomes": [{"name": name, "ask": price} for name, price, _, _ in parsed],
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


def _leg_value(leg: object, name: str, default: object = None) -> object:
    val = getattr(leg, name, None)
    if val is None and isinstance(leg, dict):
        val = leg.get(name, default)
    return default if val is None else val


def _event_field(event: object, name: str, default: str = "") -> str:
    val = getattr(event, name, None)
    if val is None and isinstance(event, dict):
        val = event.get(name, default)
    return str(val or default)


def _event_legs(event: object) -> list[object]:
    legs = getattr(event, "legs", None)
    if legs is None and isinstance(event, dict):
        legs = event.get("legs")
    return list(legs) if isinstance(legs, (list, tuple)) else []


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
        self._parity_hits_last_scan = 0
        self._parity_near_miss_last_scan = 0
        self._neg_risk_hits_last_scan = 0
        self._neg_risk_near_miss_last_scan = 0
        self._paper_packages = 0
        self._paper_legs = 0
        self._paper_notional_usd = 0.0
        self._paper_fees_usd = 0.0
        self._paper_skips: dict[str, int] = defaultdict(int)
        self._last_execution: dict[str, object] | None = None

    def evaluate(
        self,
        event: object,
        asks_by_token: dict[str, tuple[float, float]],
    ) -> dict[str, Any] | None:
        fee_rate = self._settings.arb_taker_fee_rate
        legs_payload: list[dict[str, object]] = []
        for leg in _event_legs(event):
            token_id = _leg_field(leg, "token_id")
            ask_tuple = asks_by_token.get(token_id)
            if ask_tuple is None:
                return None
            ask, ask_size = ask_tuple
            fees_enabled = bool(_leg_value(leg, "fees_enabled", True))
            raw_rate = _leg_value(leg, "fee_rate", fee_rate)
            try:
                effective_rate = float(raw_rate) if fees_enabled else 0.0
            except (TypeError, ValueError):
                effective_rate = fee_rate if fees_enabled else 0.0
            legs_payload.append(
                {
                    "token_id": token_id,
                    "market_id": _leg_field(leg, "market_id"),
                    "name": _leg_field(leg, "name", "—"),
                    "outcome": _leg_field(leg, "outcome", _leg_field(leg, "name", "—")),
                    "title": _leg_field(leg, "title", _event_field(event, "title")),
                    "event_slug": _leg_field(leg, "event_slug", _event_field(event, "slug")),
                    "ask": ask,
                    "ask_size": ask_size,
                    "fees_enabled": fees_enabled,
                    "fee_rate": effective_rate,
                }
            )
        scored = score_outcome_set(
            legs_payload,
            fee_rate=fee_rate,
            edge_buffer=self._settings.arb_edge_buffer,
            near_miss_slack=self._settings.arb_near_miss_slack,
            notional_usd=self._settings.arb_shadow_notional_usd,
        )
        if scored is None:
            return None
        return {
            **scored,
            "kind": _event_field(event, "kind"),
            "title": _event_field(event, "title"),
            "slug": _event_field(event, "slug"),
            "legs": legs_payload,
        }

    def scan(
        self,
        events: list[ArbScanEvent],
        asks_by_token: dict[str, tuple[float, float]],
    ) -> list[object]:
        if not self._settings.arb_monitor_enabled:
            return []

        self._scans += 1
        fee_rate = self._settings.arb_taker_fee_rate
        buffer = self._settings.arb_edge_buffer
        slack = self._settings.arb_near_miss_slack
        notional = self._settings.arb_shadow_notional_usd

        best_hit: _Snapshot | None = None
        best_near: _Snapshot | None = None
        hits_this_scan = 0
        parity_hits_this_scan = 0
        parity_near_this_scan = 0
        neg_risk_hits_this_scan = 0
        neg_risk_near_this_scan = 0
        classified = 0
        hit_events: list[object] = []

        for event in events:
            scored = self.evaluate(event, asks_by_token)
            if scored is None:
                continue

            classified += 1
            classification = scored["class"]
            if classification == "ignore":
                continue
            slug_raw = _event_field(event, "slug")
            kind = _event_field(event, "kind")
            snapshot = _Snapshot(
                kind=kind,
                title=_event_field(event, "title"),
                slug=slug_raw or None,
                sum=float(scored["sum"]),
                fees_est=float(scored["fees_est"]),
                edge=float(scored["edge"]),
                outcomes=list(scored["outcomes"]),
            )
            if classification == "hit":
                hits_this_scan += 1
                hit_events.append(event)
                if kind == "parity":
                    self._parity_hits += 1
                    parity_hits_this_scan += 1
                else:
                    self._neg_risk_hits += 1
                    neg_risk_hits_this_scan += 1
                if snapshot.edge > self._best_edge_seen:
                    self._best_edge_seen = snapshot.edge
                if best_hit is None or snapshot.edge > best_hit.edge:
                    best_hit = snapshot
            elif classification == "near_miss":
                if kind == "parity":
                    self._parity_near_miss += 1
                    parity_near_this_scan += 1
                else:
                    self._neg_risk_near_miss += 1
                    neg_risk_near_this_scan += 1
                if best_near is None or snapshot.edge > best_near.edge:
                    best_near = snapshot

        self._exhaustive_events_last_scan = classified
        self._positive_events_last_scan = hits_this_scan
        self._parity_hits_last_scan = parity_hits_this_scan
        self._parity_near_miss_last_scan = parity_near_this_scan
        self._neg_risk_hits_last_scan = neg_risk_hits_this_scan
        self._neg_risk_near_miss_last_scan = neg_risk_near_this_scan
        if hits_this_scan:
            self._positive_event_scans += 1
        self._best_last_scan = best_hit
        self._near_miss_last_scan = best_near
        self._last_scan_ts = int(time.time())
        return hit_events

    def record_paper_execution(
        self,
        *,
        package: dict[str, Any],
        notional_usd: float,
        fees_usd: float,
        legs: int,
    ) -> None:
        self._paper_packages += 1
        self._paper_legs += legs
        self._paper_notional_usd += notional_usd
        self._paper_fees_usd += fees_usd
        self._last_execution = {
            "ts": int(time.time()),
            "kind": package.get("kind"),
            "title": package.get("title"),
            "slug": package.get("slug"),
            "edge": package.get("edge"),
            "notional_usd": notional_usd,
            "fees_usd": fees_usd,
            "legs": legs,
        }

    def record_paper_skip(self, reason: str) -> None:
        self._paper_skips[reason] += 1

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
            "parity_hits_last_scan": self._parity_hits_last_scan,
            "parity_near_miss_last_scan": self._parity_near_miss_last_scan,
            "neg_risk_hits_last_scan": self._neg_risk_hits_last_scan,
            "neg_risk_near_miss_last_scan": self._neg_risk_near_miss_last_scan,
            "paper_execution_enabled": self._settings.arb_paper_execution_enabled,
            "paper_packages": self._paper_packages,
            "paper_legs": self._paper_legs,
            "paper_notional_usd": self._paper_notional_usd,
            "paper_fees_usd": self._paper_fees_usd,
            "paper_skips": dict(self._paper_skips),
            "last_execution": self._last_execution,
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
                    {
                        "token_id": leg.token_id,
                        "market_id": leg.condition_id,
                        "name": leg.outcome,
                        "outcome": leg.outcome,
                        "title": leg.title,
                        "event_slug": leg.event_slug,
                        "fees_enabled": leg.fees_enabled,
                        "fee_rate": leg.taker_fee_rate,
                    }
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
                    {
                        "token_id": leg.token_id,
                        "market_id": leg.condition_id,
                        "name": leg.outcome,
                        "outcome": leg.outcome,
                        "title": leg.title,
                        "event_slug": leg.event_slug,
                        "fees_enabled": leg.fees_enabled,
                        "fee_rate": leg.taker_fee_rate,
                    }
                    for leg in leg_list
                ],
            }
        )
    return events
