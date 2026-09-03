"""`/pausar`, `/reanudar`, `/rendimiento` and `/porque`.

The pause is the only command that changes behaviour, so what it must NOT do
matters as much as what it does: it gates entries and leaves every exit path
running, because walking away from open positions is more dangerous than
holding them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from weather_trader.paper.models import PaperClosedTrade, PaperSignal
from weather_trader.runtime import DiscoveryRuntime


class _StubPaperEngine:
    def __init__(
        self,
        *,
        closed_trades: tuple[PaperClosedTrade, ...] = (),
        signals: tuple[PaperSignal, ...] = (),
        positions: dict[str, object] | None = None,
    ) -> None:
        self.closed_trades = closed_trades
        self.signals = list(signals)
        self.positions = positions or {}
        self.orders: dict[str, object] = {}


def _runtime(**kwargs: object) -> DiscoveryRuntime:
    runtime = object.__new__(DiscoveryRuntime)
    runtime._paper = _StubPaperEngine(**kwargs)  # type: ignore[arg-type,assignment]
    runtime._paper_entries_paused = False
    runtime._paper_entries_paused_at = None
    return runtime


def _trade(
    index: int,
    *,
    pnl: str,
    tier: str = "two_source",
    city: str | None = None,
    hold: str = "600",
) -> PaperClosedTrade:
    return PaperClosedTrade(
        trade_id=f"t-{index}",
        market_id=f"m-{index}",
        title=f"Market {index}",
        city=city or f"City{index}",
        target_date=date(2026, 9, 3),
        outcome="No",
        entry_average=Decimal("0.95"),
        exit_price=Decimal("0.99"),
        shares=Decimal("10"),
        pnl=Decimal(pnl),
        closed_at=datetime(2026, 9, 3, 12, tzinfo=UTC),
        reason="exit_0.99",
        hold_seconds=Decimal(hold),
        first_mover_tier=tier,  # type: ignore[arg-type]
    )


def _signal(
    *,
    city: str = "Madrid",
    market_id: str = "m-1",
    allowed: bool = False,
    reasons: tuple[str, ...] = ("monotonic_confirmation_required",),
    when: datetime | None = None,
) -> PaperSignal:
    return PaperSignal(
        signal_id=f"s-{market_id}",
        market_id=market_id,
        token_id="tok",
        title=f"Highest temperature in {city}",
        city=city,
        target_date=date(2026, 9, 3),
        outcome="No",
        generated_at=when or datetime(2026, 9, 3, 12, tzinfo=UTC),
        model_probability=Decimal("0.9812"),
        ask_price=Decimal("0.94"),
        fair_price=Decimal("0.96"),
        net_edge=Decimal("0.008"),
        expected_value=Decimal("0.01"),
        weather_age_seconds=240,
        observed_extreme=Decimal("30.1"),
        observed_unit="°C",
        model_version="v1",
        allowed=allowed,
        reasons=reasons,
        station_id="LEMD",
    )


async def test_pause_stops_entries_but_keeps_managing_open_positions() -> None:
    runtime = _runtime(positions={"a": object(), "b": object()})

    reply = await runtime._handle_telegram_command("/pausar")

    assert runtime._paper_entries_paused is True
    assert isinstance(reply, str)
    assert "PAUSADO" in reply
    # The safety property the operator needs stated out loud.
    assert "2</b> posiciones abiertas" in reply
    assert "siguen gestionándose" in reply
    assert "Stop-loss" in reply
    # An in-memory pause that silently vanished on restart would be a trap.
    assert "NO sobrevive" in reply


async def test_resume_clears_the_pause() -> None:
    runtime = _runtime()
    await runtime._handle_telegram_command("/pausar")

    reply = await runtime._handle_telegram_command("/reanudar")

    assert runtime._paper_entries_paused is False
    assert runtime._paper_entries_paused_at is None
    assert isinstance(reply, str)
    assert "REANUDADO" in reply


async def test_pausing_twice_reports_how_long_it_has_been_paused() -> None:
    runtime = _runtime()
    await runtime._handle_telegram_command("/pausar")
    first = runtime._paper_entries_paused_at

    reply = await runtime._handle_telegram_command("/pausar")

    # The original timestamp must survive, or the elapsed time resets on every
    # repeated tap of the keyboard button.
    assert runtime._paper_entries_paused_at == first
    assert isinstance(reply, str)
    assert "desde hace" in reply


async def test_performance_warns_while_the_sample_is_thin() -> None:
    """A win rate over a handful of trades is noise and must say so."""

    runtime = _runtime(
        closed_trades=tuple(_trade(i, pnl="1.00") for i in range(5))
    )

    reply = await runtime._handle_telegram_command("/rendimiento")

    assert isinstance(reply, str)
    assert "100.0%" in reply
    assert "demasiado pequeña" in reply


async def test_performance_drops_the_warning_once_the_sample_is_large() -> None:
    runtime = _runtime(
        closed_trades=tuple(_trade(i, pnl="1.00") for i in range(40))
    )

    reply = await runtime._handle_telegram_command("/rendimiento")

    assert isinstance(reply, str)
    assert "demasiado pequeña" not in reply


async def test_performance_breaks_results_down_by_entry_lane() -> None:
    """Which lane earns and which loses is the actionable split."""

    runtime = _runtime(
        closed_trades=(
            _trade(1, pnl="2.00", tier="two_source"),
            _trade(2, pnl="1.00", tier="two_source"),
            _trade(3, pnl="-5.00", tier="none"),
        )
    )

    reply = await runtime._handle_telegram_command("/rendimiento")

    assert isinstance(reply, str)
    assert "dos fuentes" in reply
    assert "sin sello (pronóstico)" in reply
    assert "-$5.00" in reply
    assert "66.7%" in reply


async def test_performance_handles_an_empty_history() -> None:
    reply = await _runtime()._handle_telegram_command("/rendimiento")

    assert isinstance(reply, str)
    assert "Todavía no hay operaciones" in reply


async def test_why_explains_the_blocking_gates_for_one_city() -> None:
    runtime = _runtime(
        signals=(
            _signal(city="Madrid", reasons=("monotonic_confirmation_required",)),
            _signal(city="Lisboa", market_id="m-2"),
        )
    )

    reply = await runtime._handle_telegram_command("/porque Madrid")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert "Madrid" in combined
    assert "Lisboa" not in combined
    assert "falta confirmación monotónica" in combined
    # The numbers that let the operator judge the gate for themselves.
    assert "0.94" in combined
    assert "LEMD" in combined
    assert "30.1" in combined


async def test_why_matches_case_insensitively_and_on_a_partial_name() -> None:
    runtime = _runtime(signals=(_signal(city="Mexico City"),))

    reply = await runtime._handle_telegram_command("/porque mexico")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert "Mexico City" in combined


async def test_why_without_an_argument_lists_the_available_cities() -> None:
    runtime = _runtime(
        signals=(_signal(city="Madrid"), _signal(city="Lisboa", market_id="m-2"))
    )

    reply = await runtime._handle_telegram_command("/porque")

    assert isinstance(reply, str)
    assert "Madrid" in reply
    assert "Lisboa" in reply
    assert "/porque Madrid" in reply


async def test_why_reports_an_unknown_city_without_pretending_to_know() -> None:
    runtime = _runtime(signals=(_signal(city="Madrid"),))

    reply = await runtime._handle_telegram_command("/porque Tokio")

    assert isinstance(reply, str)
    assert "Sin señales recientes" in reply


async def test_why_collapses_repeated_signals_to_the_newest_per_market() -> None:
    """One market emits many signals per cycle; the view must not flood."""

    base = datetime(2026, 9, 3, 12, tzinfo=UTC)
    runtime = _runtime(
        signals=tuple(
            _signal(
                city="Madrid",
                market_id="m-1",
                when=base + timedelta(seconds=index),
                reasons=("net_edge_below_threshold",),
            )
            for index in range(30)
        )
    )

    reply = await runtime._handle_telegram_command("/porque Madrid")
    combined = reply if isinstance(reply, str) else "\n".join(reply)

    assert combined.count("margen neto bajo el umbral") == 1
