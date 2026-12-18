"""The `/diagnostico` command and the enriched `/posiciones` view.

`/diagnostico` exists to answer two operator questions that `/estado` cannot:
"is the bot healthy" and "why is it not trading". Both answers are derived from
the same `health()` payload that `/healthz` serves, so the chat view and the
HTTP view can never disagree.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from weather_trader.config import Settings
from weather_trader.domain.models import DiscoveredMarket, Outcome, ResolutionSpec, TradeStatus
from weather_trader.paper.models import PaperOrder, PaperPosition
from weather_trader.runtime import (
    DiscoveryRuntime,
    _bot_win_probability_line,
    _entry_order_funnel,
)


class _StubReadModel:
    def __init__(self) -> None:
        self.specs: dict[str, ResolutionSpec] = {}
        self.markets: dict[str, object] = {}


class _StubPaperEngine:
    def __init__(self, positions: dict[str, PaperPosition]) -> None:
        self.positions = positions
        self.orders: dict[str, object] = {}
        self.closed_trades: tuple[object, ...] = ()


_HEALTHY: dict[str, str | int | float | None] = {
    "status": "ok",
    "paper_last_error": None,
    "paper_cycle_ms": 260.4,
    "paper_reaction_latency_ms": 75.5,
    "paper_cycle_stale": 0,
    "paper_market_stream_connected_connections": 6,
    "paper_market_stream_connections": 6,
    "paper_market_stream_reconnects": 2,
    "paper_market_stream_desync_repairs": 62,
    "paper_fresh_book_count": 2112,
    "paper_stale_or_desynchronized_book_count": 0,
    "paper_clob_latency_p50_ms": 156.0,
    "paper_clob_latency_p95_ms": 214.0,
    "paper_clob_throttled_responses": 0,
    "paper_clob_request_count": 32194,
    "paper_hot_weather_station_count": 20,
    "paper_weather_station_count": 48,
    "paper_primary_source_trigger_delay_seconds": 2.4,
    "paper_primary_source_page_lag_min_seconds": 728.9,
    "paper_discovered_market_count": 1100,
    "paper_candidate_count": 2112,
    "paper_recent_signal_count": 500,
    "paper_recent_authorized_signal_count": 0,
    "paper_recent_top_rejection_reasons": "monotonic_confirmation_required:449,quantum_gate:7",
    "paper_persistence_queue_depth": 0,
    "paper_persistence_queue_capacity": 64,
    "paper_persistence_dropped_batches": 0,
    "paper_orphan_position_count": 0,
    "paper_closed_trade_count": 5,
    "paper_closed_trade_win_count": 5,
    "paper_quarantined_station_ids": "ZGSZ",
    "paper_blind_station_ids": "",
}


def _runtime_with_health(**overrides: object) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    payload = {**_HEALTHY, **overrides}
    runtime.health = lambda: payload  # type: ignore[method-assign,assignment]
    return runtime


async def test_diagnostics_reports_all_clear_when_nothing_is_wrong() -> None:
    reply = await _runtime_with_health()._handle_telegram_command("/diagnostico")

    assert isinstance(reply, str)
    assert "Todo en orden" in reply
    assert "🔴" not in reply
    # Every section the operator relies on is present.
    for section in ("MOTOR", "MERCADO", "CLIMA", "POR QUÉ NO OPERA", "PERSISTENCIA"):
        assert section in reply
    assert "Sin throttling" in reply


async def test_diagnostics_names_the_failing_component() -> None:
    reply = await _runtime_with_health(
        status="degraded",
        paper_weather_refresh_error="connect timeout",
        paper_market_stream_connected_connections=4,
    )._handle_telegram_command("/diagnostico")

    assert isinstance(reply, str)
    assert "Con problemas" in reply
    # Naming the component is the whole point -- a bare "degraded" is not
    # actionable.
    assert "clima: connect timeout" in reply
    assert "WebSocket 4/6" in reply


async def test_diagnostics_flags_silent_throttling() -> None:
    """Polymarket queues instead of rejecting, so p95 is the only signal.

    A rate problem never increments an error counter: it shows up as latency
    with `throttled` still at zero, which is exactly what this warns about.
    """

    reply = await _runtime_with_health(
        paper_clob_latency_p95_ms=1800.0,
        paper_clob_throttled_responses=0,
    )._handle_telegram_command("/diagnostico")

    assert isinstance(reply, str)
    assert "Atención" in reply
    assert "posible encolado" in reply


async def test_diagnostics_counts_a_real_429_as_a_problem_not_a_warning() -> None:
    reply = await _runtime_with_health(
        paper_clob_throttled_responses=12
    )._handle_telegram_command("/diagnostico")

    assert isinstance(reply, str)
    assert "Con problemas" in reply
    assert "CLOB throttled ×12" in reply


async def test_diagnostics_translates_known_gates_and_passes_unknown_ones_through() -> None:
    reply = await _runtime_with_health()._handle_telegram_command("/diagnostico")

    assert isinstance(reply, str)
    assert "falta confirmación monotónica" in reply
    assert "×449" in reply
    # An unrecognised gate must stay diagnosable rather than collapse into a
    # vague label.
    assert "quantum_gate" in reply


async def test_salud_is_an_alias_for_diagnostico() -> None:
    reply = await _runtime_with_health()._handle_telegram_command("/salud")

    assert isinstance(reply, str)
    assert "DIAGNÓSTICO" in reply


def _position(
    index: int,
    now: datetime,
    *,
    unrealized: str = "-0.10",
    tier: str = "none",
    sources: tuple[str, ...] = (),
    stop_since: datetime | None = None,
    best_bid: str | None = None,
) -> PaperPosition:
    return PaperPosition(
        position_id=f"pos-{index}",
        market_id=f"market-{index}",
        token_id=f"token-{index}",
        title=f"Will the highest temperature in City{index} be 30°C on August 30?",
        city=f"City{index}",
        target_date=date(2026, 8, 30),
        outcome="No",
        opened_at=now - timedelta(minutes=10),
        shares=Decimal("10.5"),
        average_entry=Decimal("0.97"),
        cost_basis=Decimal("10.19"),
        mark_price=Decimal("0.96"),
        unrealized_pnl=Decimal(unrealized),
        best_bid=Decimal(best_bid) if best_bid is not None else Decimal("0.96"),
        best_ask=Decimal("0.98"),
        first_mover_tier=tier,  # type: ignore[arg-type]
        confirming_sources=sources,
        stop_loss_since=stop_since,
    )


def _positions_runtime(positions: dict[str, PaperPosition]) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._settings = Settings(execution_mode="paper")
    runtime._read_model = _StubReadModel()  # type: ignore[assignment]
    runtime._paper = _StubPaperEngine(positions)  # type: ignore[assignment]
    return runtime


async def test_positions_lead_with_a_portfolio_total() -> None:
    """Exposure must be readable without adding up the blocks by hand."""

    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = _positions_runtime(
        {f"pos-{i}": _position(i, now, unrealized="-0.10") for i in range(3)}
    )

    reply = await runtime._handle_telegram_command("/posiciones")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert "<b>3</b> abiertas" in combined
    assert "$30.57" in combined  # 3 x 10.19 deployed
    # Open P&L is shown at the bid/ask midpoint (0.97 here), not the
    # forced-sale mark: 3 x (10.5 * 0.97 - 10.19).
    expected_open = 3 * (Decimal("10.5") * Decimal("0.97") - Decimal("10.19"))
    assert f"{expected_open:+.2f}" in combined
    # A percentage, because the same -$0.30 means different things at
    # different position sizes.
    assert "%" in combined


async def test_positions_distinguish_a_sealed_position_from_a_forecast_one() -> None:
    """The same red number is exit-speed risk on one and being wrong on the other."""

    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = _positions_runtime(
        {
            "sealed": _position(
                1, now, tier="two_source", sources=("nws_tgftp_metar", "checkwx_metar")
            ),
            "forecast": _position(2, now),
        }
    )

    reply = await runtime._handle_telegram_command("/posiciones")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert "Sellada" in combined
    assert "dos fuentes" in combined
    assert "nws_tgftp_metar" in combined
    assert "Sin sellar" in combined
    assert "Selladas</b>  1/2" in combined


async def test_positions_surface_an_active_stop_loss_countdown() -> None:
    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = _positions_runtime(
        {"stopping": _position(1, now, stop_since=now - timedelta(seconds=25))}
    )

    reply = await runtime._handle_telegram_command("/posiciones")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert "Stop-loss contando" in combined
    assert "stop activo" in combined


async def test_positions_show_the_real_market_probability_not_just_a_gap() -> None:
    """2026-09-09, explicit user request: the panel used to say "objetivo
    0.99 · faltan 0.48", a bare subtraction that reads like a simple
    countdown to a sale that is not actually progressing -- and never
    surfaced the market's own current probability, which had to be looked
    up by hand on Polymarket every time. `best_bid` already is that price;
    this only relabels it.
    """

    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = _positions_runtime(
        {"far": _position(1, now, best_bid="0.51")}
    )

    reply = await runtime._handle_telegram_command("/posiciones")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert "Probabilidad de mercado" in combined
    assert "51% ahora" in combined
    assert "entró en 97%" in combined
    assert "🔻" in combined
    # The old bare-subtraction wording must be gone.
    assert "faltan" not in combined
    assert "objetivo 0.99" not in combined
    # A buyer nowhere near the resting 0.99 ask is named plainly.
    assert "sin comprador real cerca todavía" in combined


async def test_positions_note_a_buyer_closing_in_on_the_ask() -> None:
    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = _positions_runtime(
        {"close": _position(1, now, best_bid="0.95")}
    )

    reply = await runtime._handle_telegram_command("/posiciones")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert "comprador acercándose" in combined
    assert "🔻" in combined  # 0.95 < 0.97 entry, still moved against us


def _market(market_id: str, slug: str, *, event_slug: str = "") -> DiscoveredMarket:
    return DiscoveredMarket(
        market_id=market_id,
        condition_id="condition",
        event_id="event",
        event_slug=event_slug,
        slug=slug,
        question="Will the highest temperature in City1 be 30°C on August 30?",
        description="rules",
        resolution_source="https://www.weather.gov/wrh/timeseries?site=xxxx",
        outcomes=(Outcome(label="Yes", token_id="yes"), Outcome(label="No", token_id="no")),
        restricted=False,
        accepting_orders=True,
        rule_hash="a" * 64,
        status=TradeStatus.RESEARCH_ONLY,
    )


async def test_position_title_links_to_the_polymarket_event() -> None:
    """2026-09-11, explicit user request: the market name in /posiciones opens

    the market on Polymarket instead of being plain text.
    """

    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = _positions_runtime({"pos-1": _position(1, now)})
    runtime._read_model.markets = {  # type: ignore[attr-defined]
        "market-1": _market(
            "market-1",
            "highest-temperature-in-city1-on-august-30-2026-30c",
        )
    }

    reply = await runtime._handle_telegram_command("/posiciones")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert (
        '<a href="https://polymarket.com/event/'
        "highest-temperature-in-city1-on-august-30-2026\">"
    ) in combined


async def test_position_title_stays_plain_text_without_a_known_market() -> None:
    """No market in the read model (or no derivable slug) must never crash

    the command -- it just falls back to plain, unlinked text.
    """

    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    runtime = _positions_runtime({"pos-1": _position(1, now)})

    reply = await runtime._handle_telegram_command("/posiciones")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert isinstance(reply, str | list)
    assert "<a href=" not in combined
    assert "City1 be 30" in combined


@pytest.mark.parametrize("command", ["/posiciones", "/diagnostico"])
async def test_replies_stay_within_telegram_limits(command: str) -> None:
    now = datetime(2026, 8, 30, 12, tzinfo=UTC)
    if command == "/posiciones":
        runtime = _positions_runtime(
            {f"pos-{i}": _position(i, now) for i in range(14)}
        )
    else:
        runtime = _runtime_with_health()

    reply = await runtime._handle_telegram_command(command)

    for page in reply if isinstance(reply, list) else [reply]:
        assert len(page) <= 4096


def _entry_order(
    index: int, *, status: str, cancel_reason: str | None = None
) -> PaperOrder:
    now = datetime(2026, 9, 4, 3, tzinfo=UTC)
    return PaperOrder(
        order_id=f"o-{index}",
        signal_id=f"s-{index}",
        market_id=f"m-{index}",
        token_id=f"t-{index}",
        title=f"Market {index}",
        city="Cape Town",
        target_date=date(2026, 9, 4),
        outcome="No",
        side="BUY",
        purpose="ENTRY",
        limit_price=Decimal("0.97"),
        original_shares=Decimal(10),
        remaining_shares=Decimal(0) if status == "FILLED" else Decimal(10),
        queue_ahead_shares=Decimal(0),
        submitted_at=now,
        expires_at=now + timedelta(seconds=300),
        status=status,  # type: ignore[arg-type]
        cancel_reason=cancel_reason,
    )


def test_entry_funnel_reports_the_fill_rate_and_why_the_rest_went() -> None:
    """The number the passive-entry design lives or dies by.

    A fill rate this low was invisible until now: it had to be derived by hand
    from the order list, which is why 268 expiries against 5 fills went
    unnoticed.
    """

    payload = _entry_order_funnel(
        [
            _entry_order(1, status="FILLED"),
            _entry_order(2, status="EXPIRED", cancel_reason="maker_ttl_expired"),
            _entry_order(3, status="EXPIRED", cancel_reason="maker_ttl_expired"),
            _entry_order(
                4, status="CANCELLED", cancel_reason="entry_book_repriced_against_us"
            ),
            _entry_order(5, status="OPEN"),
        ]
    )

    assert payload["paper_entry_orders_open"] == 1
    assert payload["paper_entry_orders_resolved"] == 4
    assert payload["paper_entry_orders_filled"] == 1
    assert payload["paper_entry_order_fill_rate"] == 0.25
    assert payload["paper_entry_order_expiry_reasons"] == "maker_ttl_expired:2"
    assert (
        payload["paper_entry_order_cancel_reasons"]
        == "entry_book_repriced_against_us:1"
    )


def test_entry_funnel_reports_zero_rather_than_dividing_by_nothing() -> None:
    payload = _entry_order_funnel([])

    assert payload["paper_entry_orders_resolved"] == 0
    assert payload["paper_entry_order_fill_rate"] == 0.0


def test_bot_win_probability_line_reads_as_a_percentage_with_its_basis() -> None:
    """The bot's own confidence, shown the way the user asked for it -- a
    percentage -- and never above the engine's 99.95% cap, with the basis
    (forecast vs sealed observation) spelled out so it is not read as a promise."""

    forecast = _bot_win_probability_line(Decimal("0.9972"), sealed=False)
    assert "99.7%" in forecast
    assert "pronóstico" in forecast

    sealed = _bot_win_probability_line(Decimal("0.9995"), sealed=True)
    assert "99.9%" in sealed or "100.0%" in sealed
    assert "sellada" in sealed
    assert "100.0%" not in _bot_win_probability_line(Decimal(1), sealed=True)



def test_position_fair_pnl_uses_the_midpoint_and_flags_air_pockets() -> None:
    """Miami 2026-09-14: 25.76 shares at 0.971; lone bid 0.51, sellers at 0.96.
    Forced-sale P&L read -$12 on a bet the sellers valued at 0.96."""

    from weather_trader.paper import PaperPosition
    from weather_trader.runtime import _position_fair_pnl

    def position(bid, ask):
        return PaperPosition(
            position_id="p", market_id="m", token_id="t", title="t", city="Miami",
            target_date=date(2026, 9, 14), outcome="No",
            opened_at=datetime(2026, 9, 14, 16, tzinfo=UTC), shares=Decimal("25.76"),
            average_entry=Decimal("0.971"), cost_basis=Decimal("25.03"), mark_price=Decimal("0.51"),
            unrealized_pnl=Decimal("-12.21"), best_bid=bid, best_ask=ask,
        )

    fair, air = _position_fair_pnl(position(Decimal("0.51"), Decimal("0.96")))
    assert air is True
    assert Decimal("-6.5") < fair < Decimal("-5.5")  # midpoint 0.735

    fair, air = _position_fair_pnl(position(Decimal("0.93"), Decimal("0.97")))
    assert air is False
    assert Decimal(-1) < fair < Decimal(0)

    fair, air = _position_fair_pnl(position(None, None))
    assert air is False and fair == Decimal("25.76") * Decimal("0.51") - Decimal("25.03")
