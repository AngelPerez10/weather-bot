from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from weather_trader.domain.models import (
    DiscoveredMarket,
    Outcome,
    ResolutionSpec,
    TradeStatus,
)
from weather_trader.resolution_rules import ResolutionRulesParser

TEMPERATURE_MARKET = re.compile(
    r"\b(highest|lowest|maximum|minimum|max|min)\s+temperature\b|"
    r"\btemperatura\s+m[aá](?:xima|nima)\b",
    re.IGNORECASE,
)


class MarketDiscoveryService:
    def __init__(self, parser: ResolutionRulesParser) -> None:
        self._parser = parser

    def parse_events(
        self, events: Iterable[dict[str, Any]]
    ) -> list[tuple[DiscoveredMarket, ResolutionSpec]]:
        results: list[tuple[DiscoveredMarket, ResolutionSpec]] = []
        seen: set[str] = set()
        for event in events:
            title = str(event.get("title", ""))
            description = str(event.get("description", ""))
            if not TEMPERATURE_MARKET.search(f"{title} {description}"):
                continue
            for raw_market in event.get("markets") or []:
                market_id = str(raw_market.get("id", ""))
                if not market_id or market_id in seen:
                    continue
                seen.add(market_id)
                rules = str(raw_market.get("description") or description)
                spec = self._parser.parse(
                    market_id=market_id,
                    question=str(raw_market.get("question", "")),
                    rules=rules,
                    resolution_source=self._optional_str(
                        raw_market.get("resolutionSource")
                        or event.get("resolutionSource")
                    ),
                )
                results.append((self._market(event, raw_market, spec), spec))
        return results

    def _market(
        self, event: dict[str, Any], raw: dict[str, Any], spec: ResolutionSpec
    ) -> DiscoveredMarket:
        restricted = bool(raw.get("restricted", event.get("restricted", False)))
        accepting_orders = bool(raw.get("acceptingOrders", False))
        outcomes, outcomes_complete = self._outcomes(raw)
        reasons = list(spec.ambiguities)
        if not outcomes_complete:
            reasons.append("outcome_token_mismatch")
        if restricted:
            reasons.append("market_restricted")
        if not bool(raw.get("enableOrderBook", False)):
            reasons.append("order_book_unavailable")
        if not accepting_orders:
            reasons.append("not_accepting_orders")
        return DiscoveredMarket(
            market_id=str(raw["id"]),
            condition_id=str(raw.get("conditionId", "")),
            event_id=str(event.get("id", "")),
            # Polymarket web pages use /event/{event_slug}, not the market slug.
            event_slug=str(event.get("slug") or raw.get("slug") or ""),
            slug=str(raw.get("slug", "")),
            question=str(raw.get("question", "")),
            description=str(raw.get("description") or event.get("description", "")),
            resolution_source=spec.resolution_source,
            outcomes=outcomes,
            liquidity=self._decimal(raw.get("liquidity")),
            volume=self._decimal(raw.get("volume")),
            closes_at=self._datetime(raw.get("endDate")),
            restricted=restricted,
            accepting_orders=accepting_orders,
            rule_hash=spec.rules_hash,
            status=TradeStatus.RESEARCH_ONLY if not reasons else TradeStatus.NO_TRADE,
            no_trade_reasons=tuple(sorted(set(reasons))),
        )

    def _outcomes(self, raw: dict[str, Any]) -> tuple[tuple[Outcome, ...], bool]:
        labels = self._json_list(raw.get("outcomes"))
        token_ids = self._json_list(raw.get("clobTokenIds"))
        complete = bool(labels) and len(labels) == len(token_ids)
        parsed = tuple(
            Outcome(label=str(label), token_id=str(token))
            for label, token in zip(labels, token_ids, strict=False)
            if str(label) and str(token)
        )
        return parsed, complete and len(parsed) == len(labels)

    @staticmethod
    def _json_list(value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return []
            return parsed if isinstance(parsed, list) else []
        return []

    @staticmethod
    def _optional_str(value: Any) -> str | None:
        return str(value).strip() or None if value is not None else None

    @staticmethod
    def _decimal(value: Any) -> Decimal | None:
        try:
            return Decimal(str(value)) if value is not None else None
        except (InvalidOperation, ValueError):
            return None

    @staticmethod
    def _datetime(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None
