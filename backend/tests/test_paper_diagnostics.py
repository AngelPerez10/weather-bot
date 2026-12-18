from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import httpx
from paper_engine_helpers import _candidate, _verified_contract

from weather_trader.analysis.realized_results import performance
from weather_trader.api.app import create_app
from weather_trader.config import Settings
from weather_trader.paper.models import PaperClosedTrade
from weather_trader.runtime import DiscoveryRuntime

NOW = datetime(2026, 8, 7, 20, tzinfo=UTC)


def _trade(city, pnl, minute, reason="market_resolution_loss"):
    return PaperClosedTrade(
        trade_id=str(minute),
        market_id=str(minute),
        city=city,
        title=city,
        outcome="No",
        target_date=NOW.date(),
        station_id="LFPB",
        reason=reason,
        closed_at=NOW + timedelta(minutes=minute),
        shares=D(10),
        entry_average=D("0.85"),
        exit_price=D("0.90"),
        entry_fee=D(".01"),
        exit_fee=D(".02"),
        pnl=D(pnl),
    )


def test_performance_ranks_net_not_win_count_and_keeps_losses():
    summary = performance(
        [
            _trade("Paris", "-4.5", 3),
            _trade("Paris", ".5", 1),
            _trade("Paris", ".5", 2),
            _trade("Milan", ".25", 4),
        ]
    )
    assert summary.closes == 4
    assert summary.net == D("-3.25")
    assert summary.fees == D(".12")
    assert summary.max_drawdown == D("4.5")
    assert [c.city for c in summary.cities] == ["Milan", "Paris"]
    assert summary.cities[1].wins == 2 and summary.cities[1].cost == D("25.50")
    assert summary.losses[0].average_wins_to_recover == 11
    assert summary.losses[0].category == "settlement"


def test_no_proven_win_is_not_a_zero_cost_recovery():
    summary = performance([_trade("Paris", "-.02", 1, "full_exit_0.99")])
    assert summary.losses[0].category == "fees"
    assert summary.losses[0].average_wins_to_recover is None
    assert performance([]).profit_factor is None


async def test_diagnostics_endpoint_is_read_only_and_preserves_decimal_precision(tmp_path):
    app = create_app()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    assert (await client.get("/v1/paper/diagnostics")).status_code == 503
    runtime = DiscoveryRuntime(
        Settings(
            execution_mode="paper",
            database_enabled=False,
            paper_bankroll=D(1000),
            paper_daily_loss_fraction=D(".015"),
            paper_limit_open_daily_risk=True,
            paper_confirmation_study_path=str(tmp_path / "study.sqlite3"),
            paper_race_log_path=str(tmp_path / "race.jsonl"),
        ),
        app.state.read_model,
    )
    app.state.runtime = runtime
    try:
        await runtime._study.restore(NOW)
        runtime._paper.closed_trades.append(_trade("Paris", "-3.244171469145", 1))
        response = await client.get("/v1/paper/diagnostics")
        assert response.status_code == 200
        body = response.json()
        assert body["performance"]["net"] == "-3.244171469145"
        assert D(body["risk"]["daily_limit"]) == 15
        assert [row["seconds"] for row in body["study"]["delays"]] == [0, 2, 5, 20]
        assert all(row["net"] is None for row in body["study"]["delays"])
        assert body["discovery"]["recent_interval"] == 15
        assert (await client.post("/v1/paper/diagnostics")).status_code == 405
        assert not runtime._paper.orders and not runtime._study.rows
    finally:
        await client.aclose()
        await runtime._close_clients()


async def test_blocked_awc_and_unaffordable_order_are_visible_without_refreshing_weather(
    monkeypatch,
):
    app = create_app()
    runtime = DiscoveryRuntime(
        Settings(
            execution_mode="paper",
            database_enabled=False,
            paper_bankroll=D(1000),
            paper_daily_loss_fraction=D(".015"),
            paper_limit_open_daily_risk=True,
            paper_first_mover_primary_confirmation_seconds=0,
            paper_min_order_notional=D(10),
            paper_require_contractual_seal=True,
        ),
        app.state.read_model,
    )
    app.state.runtime = runtime
    clock = 100.0
    monkeypatch.setattr("weather_trader.weather.aviation_quota.monotonic", lambda: clock)
    monkeypatch.setattr(runtime, "_active_observation_station_ids", lambda now: ["KJFK"])
    try:
        runtime._weather.quota.back_off(3600)
        previous = NOW - timedelta(minutes=5)
        runtime._paper.last_weather_at = previous
        await runtime._refresh_weather(NOW)
        assert runtime._paper.last_weather_at == previous
        assert runtime._paper_weather_refresh_error == "AviationRateLimited"
        runtime._paper.closed_trades.append(_trade("Paris", "-8", 0))
        candidate = _verified_contract(_candidate(NOW, ".94", ".95", ask_size="100"))
        runtime._book_cache[candidate.token_id] = candidate.book
        runtime._book_metadata.add(candidate.token_id)
        _, signals = runtime._paper.cycle([candidate], NOW)
        assert not runtime._paper.orders and not signals[0].allowed
        assert runtime._signal_audit.select(signals) == signals
        assert not runtime._signal_audit.select(signals)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            health = (await client.get("/healthz")).json()["discovery"]
            assert health["paper_awc_blocked_seconds"] == 3600
            assert health["paper_awc_http_429_count"] == 1
            assert health["paper_awc_deferred_weather"] == 1
            body = (await client.get("/v1/paper/diagnostics")).json()
            assert body["discovery"]["awc_blocked_seconds"] == 3600
            assert body["discovery"]["book_minimum_lots"] == {"5": 1}
            assert "awc_rate_limited" in body["discovery"]["errors"]
            (row,) = body["entry_blocks"]
            assert row["reason"] == "daily_risk_below_minimum"
            assert D(row["budget"]) == 7 and D(row["minimum"]) == 10
            clock += 3600
            recovered = (await client.get("/v1/paper/diagnostics")).json()["discovery"]
            assert recovered["awc_blocked_seconds"] == 0
            assert "awc_rate_limited" not in recovered["errors"]
    finally:
        await runtime._close_clients()
