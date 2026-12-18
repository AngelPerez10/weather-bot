"""Incremental discovery is additive. Only an exact URL can prove a contract."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from paper_engine_helpers import _candidate, _verified_contract

from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.discovery.gamma import GammaClient
from weather_trader.paper import PaperTradingEngine
from weather_trader.runtime import DiscoveryRuntime
from weather_trader.weather.aviation_quota import AviationQuota
from weather_trader.weather.validation import ResolutionSourceVerifier, SourceHealth

URL = "https://www.weather.gov/wrh/timeseries?site=khou"
QUESTION = "Will the lowest temperature in Houston be 22°C on August 29?"


def _event(mid: str) -> dict:
    return {
        "id": "event-" + mid,
        "title": "Lowest temperature in Houston on August 29?",
        "markets": [
            {
                "id": mid,
                "question": QUESTION,
                "description": "KHOU Station in degrees Celsius. Available here: " + URL,
                "enableOrderBook": True,
                "acceptingOrders": True,
                "restricted": True,
                "outcomes": ["Yes", "No"],
                "clobTokenIds": ["yes-" + mid, "no-" + mid],
            }
        ],
    }


@pytest.fixture
async def runtime():
    instance = DiscoveryRuntime(
        Settings(
            database_enabled=False,
            execution_mode="paper",
            allowed_resolution_hosts=frozenset({"www.weather.gov"}),
        ),
        ReadModel(),
    )
    await instance._client.aclose()
    await instance._source_verifier.aclose()
    instance._client = AsyncMock()
    instance._source_verifier = AsyncMock()
    instance._source_verifier.verify.return_value = SourceHealth(True, datetime.now(UTC))

    async def initial():
        yield _event("1")

    instance._client.iter_active_events = initial
    try:
        yield instance
    finally:
        await instance._close_clients()


async def test_gamma_fast_scan_never_paginates():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"events": [_event("2")], "next_cursor": "skip"})

    client = GammaClient("https://gamma.test", 2, transport=httpx.MockTransport(handler))
    try:
        assert await client.recent_events(24) == [_event("2")]
    finally:
        await client.aclose()
    assert len(requests) == 1
    assert dict(requests[0].url.params) == {
        "limit": "24",
        "active": "true",
        "closed": "false",
        "tag_slug": "weather",
        "order": "id",
        "ascending": "false",
    }


async def test_notice_only_wakes_gamma_and_incremental_merge_keeps_old_markets(runtime):
    assert await runtime.refresh() == 1
    stream = runtime._market_stream
    for mid, question in [("1", QUESTION), ("2", "Other"), ("3", None)]:
        stream.handle_message(
            json.dumps({"event_type": "new_market", "id": mid, "question": question})
        )
    assert not runtime._discovery_wakeup.is_set()
    stream.handle_message(json.dumps({"event_type": "new_market", "id": "2", "question": QUESTION}))
    assert runtime._discovery_wakeup.is_set()
    assert list(runtime._read_model.markets) == ["1"]
    assert not stream.books
    runtime._client.recent_events.return_value = [_event("2"), _event("2")]
    assert await runtime._refresh_recent() == 1
    assert await runtime._refresh_recent() == 0
    assert list(runtime._read_model.markets) == ["1", "2"]
    assert runtime._discovery_added_count == 1
    assert runtime._discovery_recent_count == 2
    runtime._source_verifier.verify.assert_awaited_once_with(URL)
    assert await runtime.refresh() == 1
    assert list(runtime._read_model.markets) == ["1"]


async def test_recent_scan_applies_activation_and_contract_changes_without_double_count(runtime):
    await runtime.refresh()
    event = _event("1")
    market = event["markets"][0]
    market["acceptingOrders"] = False
    runtime._client.recent_events.return_value = [event]
    assert await runtime._refresh_recent() == 0
    assert "not_accepting_orders" in runtime._read_model.markets["1"].no_trade_reasons
    market.update(acceptingOrders=True, restricted=False)
    assert await runtime._refresh_recent() == 0
    assert runtime._read_model.markets["1"].accepting_orders
    market["closed"] = True
    assert await runtime._refresh_recent() == 0
    assert not runtime._read_model.markets["1"].accepting_orders
    market["resolutionSource"] = URL + "&new=true"
    runtime._source_verifier.verify.return_value = SourceHealth(False, datetime.now(UTC))
    await runtime._refresh_recent()
    assert "primary_source_unverified" in runtime._read_model.specs["1"].ambiguities
    assert runtime._discovery_added_count == 0


async def test_verification_budget_checks_active_days_first_and_never_extends_proof(runtime):
    await runtime.refresh()
    now = datetime.now(UTC)
    runtime._settings = runtime._settings.model_copy(
        update={"resolution_source_verify_concurrency": 1}
    )
    spec = runtime._read_model.specs["1"]
    active = spec.model_copy(
        update={
            "observation_window_start": now - timedelta(hours=1),
            "observation_window_end": now + timedelta(hours=23),
        }
    )
    future = spec.model_copy(
        update={
            "resolution_source": URL + "&date=tomorrow",
            "observation_window_start": now + timedelta(hours=23),
            "observation_window_end": now + timedelta(hours=47),
        }
    )
    runtime._source_retry_at[URL] = now
    assert runtime._due_batch([future, active], now) == {URL}
    proof = runtime._verified_sources[URL]
    runtime._source_verifier.verify.return_value = SourceHealth(False, now, "verification_deferred")
    await runtime._verify_resolution_sources({URL}, now)
    assert runtime._verified_sources[URL] == proof
    assert runtime._source_retry_at[URL] == now + timedelta(seconds=5)
    assert URL not in runtime._source_failures
    assert not runtime._verified_source_set(proof[1] + timedelta(seconds=1800))


async def test_quota_reserves_observation_capacity_and_expires(monkeypatch):
    now = 100.0
    monkeypatch.setattr("weather_trader.weather.aviation_quota.monotonic", lambda: now)
    quota = AviationQuota(per_minute=3, weather_reserve=1, spacing=0)
    host = "aviationweather.gov"
    transport = httpx.MockTransport(lambda _: httpx.Response(200))
    async with httpx.AsyncClient(transport=transport) as http:
        verifier = ResolutionSourceVerifier(frozenset({host}), http, aviation_quota=quota)
        assert (await verifier.verify(f"https://{host}/a")).accessible
        assert (await verifier.verify(f"https://{host}/b")).accessible
        assert (await verifier.verify(f"https://{host}/c")).reason == "verification_deferred"
        assert await quota.reserve()
        assert quota.last_minute == 3
        assert quota.probe_retry_seconds == 60
        assert quota.deferred == 1
        now += 60
        assert quota.last_minute == 0
        assert (await verifier.verify(f"https://{host}/c")).accessible


async def test_explicit_future_rejection_defers_only_the_exact_aviation_url():
    host = "aviationweather.gov"
    transport = httpx.MockTransport(
        lambda _: httpx.Response(400, text="Data is not available in the future for date")
    )
    stamp = (datetime.now(UTC) + timedelta(hours=49)).strftime("%Y-%m-%dT%H:%M:%SZ")
    async with httpx.AsyncClient(transport=transport) as http:
        verifier = ResolutionSourceVerifier(frozenset({host, "www.weather.gov"}), http)
        result = await verifier.verify(f"https://{host}/api/data/metar?ids=KLGA&date={stamp}")
        assert not result.accessible
        assert result.reason == "source_date_unavailable"
        assert 3655 <= result.retry_after_seconds <= 3660
        assert (
            await verifier.verify(URL + "&date=" + stamp)
        ).reason == "resolution_source_http_400"
        for value in ("bad", "2024-01-01", f"{stamp}&date={stamp}"):
            result = await verifier.verify(f"https://{host}/api/data/metar?date={value}")
            assert result.reason == "resolution_source_http_400"
            assert not result.accessible


async def test_future_rejection_is_neither_verification_nor_outage(runtime):
    now = datetime.now(UTC)
    runtime._source_verifier.verify.side_effect = [
        SourceHealth(False, now, "source_date_unavailable", 3600),
        SourceHealth(True, now),
    ]
    await runtime.refresh()
    assert runtime._sources_waiting_for_date == {URL}
    assert "primary_source_unverified" in runtime._read_model.specs["1"].ambiguities
    assert runtime._source_retry_at[URL] - runtime._verified_sources[URL][1] == timedelta(hours=1)
    assert not runtime._source_failures
    assert await runtime._recheck_due_sources() == 0
    runtime._source_retry_at[URL] = now
    assert await runtime._recheck_due_sources() == 1
    assert not runtime._sources_waiting_for_date
    assert runtime._discovery_recovered_count == 0
    assert "primary_source_unverified" not in runtime._read_model.specs["1"].ambiguities


async def test_aviation_429_blocks_only_that_host_and_honors_retry_after(monkeypatch):
    now = 100.0
    monkeypatch.setattr("weather_trader.weather.aviation_quota.monotonic", lambda: now)
    quota = AviationQuota(spacing=0)
    host = "aviationweather.gov"
    transport = httpx.MockTransport(
        lambda request: (
            httpx.Response(429, headers={"Retry-After": "180"})
            if request.url.path == "/a"
            else httpx.Response(200)
        )
    )
    async with httpx.AsyncClient(transport=transport) as http:
        verifier = ResolutionSourceVerifier(
            frozenset({host, "www.weather.gov"}), http, aviation_quota=quota
        )
        assert (await verifier.verify(f"https://{host}/a")).retry_after_seconds == 180
        assert (await verifier.verify(URL)).accessible
        now += 179
        assert (await verifier.verify(f"https://{host}/b")).reason == "verification_deferred"
        now += 1
        assert (await verifier.verify(f"https://{host}/b")).accessible


async def test_transient_failure_retries_without_another_gamma_scan(runtime):
    now = datetime.now(UTC)
    runtime._source_verifier.verify.side_effect = [
        SourceHealth(False, now),
        SourceHealth(False, now),
        SourceHealth(True, now),
        SourceHealth(False, now, retry_after_seconds=180),
    ]
    await runtime.refresh()
    assert "primary_source_unverified" in runtime._read_model.specs["1"].ambiguities
    assert runtime._source_retry_at[URL] - runtime._verified_sources[URL][1] == timedelta(
        seconds=60
    )
    assert await runtime._recheck_due_sources() == 0
    assert runtime._source_verifier.verify.await_count == 1
    runtime._source_retry_at[URL] = now
    assert await runtime._recheck_due_sources() == 0
    assert runtime._source_retry_at[URL] - runtime._verified_sources[URL][1] == timedelta(
        seconds=120
    )
    runtime._source_retry_at[URL] = now
    assert await runtime._recheck_due_sources() == 1
    model = runtime._read_model
    assert "primary_source_unverified" not in model.specs["1"].ambiguities
    assert "market_restricted" in model.markets["1"].no_trade_reasons
    assert runtime._discovery_recovered_count == 1
    checked = runtime._verified_sources[URL][1]
    assert runtime._source_valid_until(URL) == checked + timedelta(seconds=1800)
    assert runtime._verified_source_set(checked + timedelta(seconds=1800)) == frozenset()
    runtime._source_retry_at[URL] = now
    assert await runtime._recheck_due_sources() == 1
    assert "primary_source_unverified" in model.markets["1"].no_trade_reasons
    assert runtime._source_retry_at[URL] - runtime._verified_sources[URL][1] == timedelta(
        seconds=180
    )
    assert runtime._paper_unverified_source_count == 1


async def test_retry_after_header_and_url_allowlist():
    transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "300"}))
    async with httpx.AsyncClient(transport=transport) as http:
        verifier = ResolutionSourceVerifier(frozenset({"www.weather.gov"}), http)
        assert (await verifier.verify(URL)).retry_after_seconds == 300
        for url in ("http://www.weather.gov", "https://www.weather.gov:8080"):
            assert (await verifier.verify(url)).reason == "resolution_source_host_not_allowed"


@pytest.mark.parametrize("change", ["rules", "source", "question"])
def test_updated_contract_cannot_fill_an_order_submitted_before_the_change(change):
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_contractual_seal=True,
            paper_taker_simulation_latency_ms=250,
            paper_first_mover_primary_confirmation_seconds=0,
        )
    )
    candidate = _verified_contract(_candidate(now, ".94", ".95", ask_size="50"))
    engine.cycle([candidate], now)
    assert engine.account(now).open_orders == 1
    spec, market = candidate.spec, candidate.market
    if change == "rules":
        spec = spec.model_copy(update={"rules_hash": "b" * 64})
        market = market.model_copy(update={"rule_hash": "b" * 64})
    elif change == "source":
        spec = spec.model_copy(update={"resolution_source": URL})
        market = market.model_copy(update={"resolution_source": URL})
    else:
        market = market.model_copy(update={"question": market.question.replace("23", "24")})
    updated = replace(candidate, market=market, spec=spec)
    later = now + timedelta(milliseconds=250)
    engine.cycle([updated], later, evaluate_entries=False)
    assert next(iter(engine.orders.values())).cancel_reason == "contract_changed"
    assert engine.account(later).open_positions == 0


def test_positive_verdict_expires_even_during_taker_latency():
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    until = now + timedelta(milliseconds=250)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_contractual_seal=True,
            paper_taker_simulation_latency_ms=250,
            paper_first_mover_primary_confirmation_seconds=0,
        )
    )
    candidate = replace(
        _verified_contract(_candidate(now, ".94", ".95", ask_size="50")),
        source_verified_until=until,
    )
    engine.cycle([candidate], now)
    assert engine.account(now).open_orders == 1
    assert not engine._signal(candidate, until).allowed
    engine.cycle([candidate], until, evaluate_entries=False)
    assert next(iter(engine.orders.values())).cancel_reason == "primary_source_unverified"
    assert engine.account(until).open_positions == 0
