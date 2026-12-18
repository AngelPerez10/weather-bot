"""Small, read-only desk view. No provider requests or disk reads."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from pydantic import BaseModel

from weather_trader.analysis.confirmation_study import NOTIONAL
from weather_trader.analysis.realized_results import Performance, performance
from weather_trader.paper.models import PaperRiskSnapshot
from weather_trader.runtime import DiscoveryRuntime


class DiscoverySummary(BaseModel):
    recent_interval: int
    last_scan: datetime | None
    scans: int
    notices: int
    early_additions: int
    verified: int
    unverified: int
    active_urls: int
    active_verified: int
    waiting_for_date: int
    recovered: int
    official_followups: int
    awc_blocked_seconds: int
    awc_retry_seconds: int
    awc_http_429_count: int
    book_minimum_lots: dict[str, int]
    errors: list[str]


class RaceSummary(BaseModel):
    reports: int
    fresh: int
    delayed: int
    historical: int
    visible_without_purchase: int
    reasons: dict[str, int]
    recent: list[dict[str, object]]


class StudySummary(BaseModel):
    ready: bool
    notional: Decimal
    latency_ms: int
    main_wait_seconds: float
    error: str | None
    delays: list[dict[str, object]]


class EntryBlock(BaseModel):
    generated_at: datetime
    market_id: str
    city: str
    title: str
    outcome: str
    reason: str
    budget: Decimal | None
    minimum: Decimal | None


class PaperDiagnostics(BaseModel):
    as_of: datetime
    code_revision: str
    discovery: DiscoverySummary
    performance: Performance
    risk: PaperRiskSnapshot
    entry_blocks: list[EntryBlock]
    races: RaceSummary
    study: StudySummary


def paper_diagnostics(runtime: DiscoveryRuntime) -> PaperDiagnostics:
    now = datetime.now(UTC)
    paper, log, study = runtime._paper, runtime._race_log, runtime._study
    quota = runtime._weather.quota
    errors = [
        name
        for name, error in (
            ("gamma", runtime._discovery_recent_error),
            ("sources", runtime._discovery_retry_error),
            ("weather", runtime._official_error or runtime._paper_weather_refresh_error),
            ("awc_rate_limited", quota.blocked_seconds),
            ("books", runtime._book_refresh_error),
            ("race_log", log.write_error if log else None),
        )
        if error
    ]
    purchased = {(p.market_id, p.outcome) for p in paper.positions.values()}
    purchased.update((t.market_id, t.outcome) for t in paper.closed_trades)
    recent = [
        {**sample, "purchased": (str(sample["market_id"]), str(sample["side"])) in purchased}
        for sample in (log.recent if log else ())
    ]
    verified = runtime._verified_source_set(now)
    active_urls = {
        spec.resolution_source
        for spec in runtime._read_model.specs.values()
        if spec.resolution_source
        and spec.observation_window_start
        and spec.observation_window_end
        and spec.observation_window_start <= now < spec.observation_window_end
    }
    return PaperDiagnostics(
        as_of=now,
        code_revision=runtime._code_revision,
        discovery=DiscoverySummary(
            recent_interval=runtime._settings.discovery_recent_interval_seconds,
            scans=runtime._discovery_recent_count,
            notices=runtime._discovery_notice_count,
            early_additions=runtime._discovery_added_count,
            verified=len(verified),
            unverified=len(runtime._verified_sources) - len(verified),
            active_urls=len(active_urls),
            active_verified=len(verified & active_urls),
            waiting_for_date=len(runtime._sources_waiting_for_date),
            recovered=runtime._discovery_recovered_count,
            official_followups=runtime._official_refreshes,
            last_scan=runtime._discovery_recent_at,
            awc_blocked_seconds=quota.blocked_seconds,
            awc_retry_seconds=quota.weather_retry_seconds,
            awc_http_429_count=quota.rate_limits,
            book_minimum_lots=dict(
                Counter(
                    format(book.min_order_size.normalize(), "f")
                    for token, book in runtime._book_cache.items()
                    if token in runtime._book_metadata
                    and runtime._stream_ready_for(token)
                    and book.synchronized
                )
            ),
            errors=errors,
        ),
        risk=paper.risk_snapshot(now),
        entry_blocks=[
            EntryBlock(
                generated_at=signal.generated_at,
                market_id=signal.market_id,
                city=signal.city,
                title=signal.title,
                outcome=signal.outcome,
                reason=signal.entry_block,
                budget=signal.entry_budget,
                minimum=signal.entry_minimum_cost,
            )
            for signal in runtime._signal_audit.recent_entry_blocks()
            if signal.entry_block
        ],
        performance=performance(paper.closed_trades[-1000:]),
        races=RaceSummary(
            reports=log.recorded if log else 0,
            fresh=log.with_fresh_book if log else 0,
            delayed=log.delayed_books if log else 0,
            historical=log.historical if log else 0,
            visible_without_purchase=sum(
                row["liquidity"] == "visible_depth" and not row["purchased"] for row in recent
            ),
            reasons=dict(log.reasons) if log else {},
            recent=recent,
        ),
        study=StudySummary(
            ready=bool(study and study.ready),
            notional=NOTIONAL,
            latency_ms=runtime._settings.paper_taker_simulation_latency_ms,
            main_wait_seconds=runtime._settings.paper_first_mover_primary_confirmation_seconds,
            error=(study.error or study.resolution_error) if study else None,
            delays=study.summary() if study and study.ready else [],
        ),
    )
