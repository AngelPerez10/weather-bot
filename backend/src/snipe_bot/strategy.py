from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Mapping

import httpx

from snipe_bot.config import Settings
from snipe_bot.models import SignalRow
from snipe_bot.polymarket import MarketCandidate, fetch_active_markets, fetch_best_ask, fetch_resolution
from snipe_bot.store import PaperStore

SKIP_REASONS = (
    "below_min_ask",
    "insufficient_depth",
    "deploy_cap",
    "insufficient_cash",
    "duplicate_position",
)


@dataclass
class CycleResult:
    considered: int = 0
    signals: int = 0
    trades: int = 0
    exits: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict)


def _empty_skip_reasons() -> dict[str, int]:
    return {reason: 0 for reason in SKIP_REASONS}


def _record_skip(skipped_reasons: dict[str, int], reason: str) -> None:
    skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1


def _candidate_field(candidate: Mapping[str, Any] | Any, name: str) -> Any:
    if isinstance(candidate, Mapping):
        return candidate[name]
    return getattr(candidate, name)


def size_order(ask: float, ask_size: float, settings: Settings) -> float | None:
    if ask < settings.min_ask:
        return None

    notional = min(settings.order_usd, ask_size * ask)
    if notional < settings.min_order_usd:
        return None
    return notional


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

        if ask < settings.min_ask:
            _record_skip(result.skipped_reasons, "below_min_ask")
            continue

        notional = size_order(ask, ask_size, settings)
        if notional is None:
            _record_skip(result.skipped_reasons, "insufficient_depth")
            continue

        result.signals += 1

        market_id = str(_candidate_field(candidate, "market_id"))
        outcome = str(_candidate_field(candidate, "outcome"))
        title = str(_candidate_field(candidate, "title"))
        category = str(_candidate_field(candidate, "category"))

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
        )
        result.trades += 1

    return result


async def run_redeems(
    store: PaperStore,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    ts: int | None = None,
) -> int:
    now = ts if ts is not None else int(time.time())
    exits = 0

    for position in list(store.open_positions()):
        resolution = await fetch_resolution(client, position.market_id, settings)
        if resolution is None or not resolution.get("closed"):
            continue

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


async def run_cycle(
    store: PaperStore,
    settings: Settings,
    client: httpx.AsyncClient,
) -> CycleResult:
    exits = await run_redeems(store, settings, client)

    if store.status != "running":
        return CycleResult(exits=exits, skipped_reasons=_empty_skip_reasons())

    candidates = await fetch_active_markets(client, settings)
    candidates_with_asks: list[dict[str, Any]] = []
    for candidate in candidates:
        ask, ask_size = await fetch_best_ask(client, candidate.token_id, settings)
        if ask is None:
            continue
        candidates_with_asks.append(
            {
                "market_id": candidate.condition_id,
                "token_id": candidate.token_id,
                "outcome": candidate.outcome,
                "title": candidate.title,
                "category": candidate.category,
                "ask": ask,
                "ask_size": ask_size,
            }
        )

    entry_result = run_entries(store, settings, candidates_with_asks)
    return CycleResult(
        considered=entry_result.considered,
        signals=entry_result.signals,
        trades=entry_result.trades,
        exits=exits,
        skipped_reasons=entry_result.skipped_reasons,
    )
