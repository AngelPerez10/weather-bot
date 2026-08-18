from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from weather_trader.config import Settings
from weather_trader.domain.models import (
    DiscoveredMarket,
    Outcome,
    ResolutionSpec,
    RoundingMethod,
    StationType,
    TradeStatus,
)
from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.paper import PaperCandidate, PaperTradingEngine, StationExtrema
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    TemperatureQuestionParser,
)
from weather_trader.weather import EnsembleExtremeForecast


def _candidate(
    now: datetime, bid: str, ask: str, *, bid_size: str = "5", ask_size: str = "10"
) -> PaperCandidate:
    question = "Will the highest temperature in Paris be 23°C or below on August 7?"
    market = DiscoveredMarket(
        market_id="market-1",
        condition_id="condition",
        event_id="event",
        slug="paris-23-below",
        question=question,
        description="rules",
        resolution_source="https://www.wunderground.com/history/daily/fr/x/LFPB",
        outcomes=(
            Outcome(label="Yes", token_id="yes"),
            Outcome(label="No", token_id="no"),
        ),
        restricted=True,
        accepting_orders=True,
        rule_hash="a" * 64,
        status=TradeStatus.NO_TRADE,
        no_trade_reasons=("market_restricted", "primary_source_unverified"),
    )
    spec = ResolutionSpec(
        market_id="market-1",
        city="Paris",
        station_id="LFPB",
        station_type=StationType.ICAO,
        resolution_source=market.resolution_source,
        timezone="Europe/Paris",
        local_date=date(2026, 8, 7),
        unit="C",
        rounding_method=RoundingMethod.REPORTED_INTEGER,
        confidence=Decimal(0),
        ambiguities=("primary_source_unverified",),
        original_rules="rules",
        rules_hash="a" * 64,
    )
    book = LocalOrderBook("no")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "no",
            "bids": [{"price": bid, "size": bid_size}],
            "asks": [{"price": ask, "size": ask_size}],
            "hash": f"{bid}-{ask}",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    represented = TemperatureQuestionParser().parse(question)
    assert represented is not None
    return PaperCandidate(
        market=market,
        spec=spec,
        represented=represented,
        extrema=StationExtrema("LFPB", date(2026, 8, 7), Decimal(25), Decimal(15), now),
        token_id="no",
        book=book,
    )


def test_paper_engine_liquidates_full_position_at_099() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    engine.cycle([_candidate(now, ".94", ".95")], now)
    assert engine.account(now).reserved_for_orders <= Decimal(12)
    assert engine.account(now).open_orders == 1

    fill_time = now + timedelta(seconds=15)
    engine.cycle(
        [_candidate(fill_time, ".93", ".94")],
        fill_time,
        [MarketTrade("no", Decimal("0.94"), Decimal(20), "SELL", fill_time)],
    )
    assert engine.account(now).open_positions == 1
    assert engine.account(now).deployed <= Decimal(12)

    engine.cycle(
        [_candidate(now + timedelta(seconds=30), ".98", ".99")],
        now + timedelta(seconds=30),
    )
    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades

    engine.cycle(
        [
            _candidate(
                now + timedelta(seconds=35),
                ".99",
                "1.00",
                bid_size="20",
            )
        ],
        now + timedelta(seconds=35),
    )
    assert engine.account(now).open_positions == 0
    assert engine.closed_trades[0].reason == "full_exit_0.99"


def test_cycle_returns_new_signals_after_audit_buffer_reaches_limit() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    _, first_signals = engine.cycle([_candidate(now, ".94", ".95")], now)
    assert len(first_signals) == 1
    engine.signals = [first_signals[0]] * 1000

    generated_at = now + timedelta(seconds=3)
    _, new_signals = engine.cycle(
        [_candidate(generated_at, ".94", ".95")],
        generated_at,
    )

    assert len(new_signals) == 1
    assert new_signals[0].generated_at == generated_at
    assert len(engine.signals) == 1000


def test_market_update_returns_new_signals_after_audit_buffer_reaches_limit() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    _, first_signals = engine.cycle([candidate], now)
    assert len(first_signals) == 1
    engine.signals = [first_signals[0]] * 1000

    generated_at = now + timedelta(seconds=3)
    refreshed = _candidate(generated_at, ".94", ".95")
    _, new_signals = engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        generated_at,
    )

    assert len(new_signals) == 1
    assert new_signals[0].generated_at == generated_at
    assert len(engine.signals) == 1000


def test_fast_exit_waits_for_confirmed_later_book() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".90",
        bid_size="50",
        ask_size="50",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_fast_exit_liquidity=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.closed_trades == []

    refreshed_at = now + timedelta(seconds=3)
    changed, _ = engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        refreshed_at,
    )
    assert changed is False
    assert engine.account(refreshed_at).open_positions == 1

    refreshed = _candidate(
        refreshed_at,
        ".99",
        ".90",
        bid_size="50",
        ask_size="50",
    )
    engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        refreshed_at,
    )

    assert engine.account(refreshed_at).open_positions == 0
    assert len(engine.closed_trades) == 1
    assert engine.closed_trades[0].exit_price == Decimal("0.99")
    assert engine.closed_trades[0].closed_at == refreshed_at
    assert engine.closed_trades[0].hold_seconds == Decimal(3)
    assert engine.closed_trades[0].exit_fee > 0


def test_websocket_market_update_enters_and_exits_without_rest_cycle() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".84",
        bid_size="50",
        ask_size="50",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_fast_exit_liquidity=True,
            paper_max_order_notional=Decimal(20),
        )
    )

    changed, signals = engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        now,
    )

    assert changed is True
    assert signals and signals[0].allowed is True
    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0

    refreshed_at = now + timedelta(seconds=5)
    refreshed = _candidate(
        refreshed_at,
        ".99",
        ".84",
        bid_size="50",
        ask_size="50",
    )
    changed, _ = engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        refreshed_at,
    )

    assert changed is True
    assert engine.account(refreshed_at).open_positions == 0
    assert len(engine.closed_trades) == 1
    assert engine.closed_trades[0].entry_average < Decimal("0.85")
    assert engine.closed_trades[0].exit_price == Decimal("0.99")
    assert engine.closed_trades[0].pnl > Decimal("2.90")


def test_entry_immediately_arms_full_gtc_exit_and_real_buy_fills_it() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".80",
        ".78",
        bid_size="50",
        ask_size="20",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_exit_confirmation_seconds=3,
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    position = engine.positions["market-1"]
    assert position.exit_order_submitted_at == now
    assert position.exit_order_price == Decimal("0.99")
    assert position.exit_queue_ahead_shares == Decimal(20)

    fill_at = now + timedelta(seconds=3)
    engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        fill_at,
        [MarketTrade("no", Decimal("0.99"), Decimal(100), "BUY", fill_at)],
    )

    assert engine.account(fill_at).open_positions == 0
    assert engine.closed_trades[-1].reason == "full_gtc_exit_0.99"
    assert engine.closed_trades[-1].exit_price == Decimal("0.99")


def test_resting_exit_queue_shrinks_when_visible_asks_are_cancelled() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper",
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_exit_confirmation_seconds=3,
    )
    engine = PaperTradingEngine(settings)
    candidate = _candidate(now, ".80", ".78", bid_size="50", ask_size="20")
    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)
    assert engine.positions["market-1"].exit_queue_ahead_shares == Decimal(20)

    refreshed_at = now + timedelta(seconds=3)
    refreshed = _candidate(
        refreshed_at, ".80", ".99", bid_size="50", ask_size="5"
    )
    engine.market_update(
        [refreshed], {refreshed.token_id: refreshed.book}, refreshed_at
    )
    assert engine.positions["market-1"].exit_queue_ahead_shares == Decimal(5)

    fill_at = refreshed_at + timedelta(seconds=1)
    engine.market_update(
        [refreshed],
        {refreshed.token_id: refreshed.book},
        fill_at,
        [MarketTrade("no", Decimal("0.99"), Decimal(30), "BUY", fill_at)],
    )
    assert engine.account(fill_at).open_positions == 0
    assert engine.closed_trades[-1].reason == "full_gtc_exit_0.99"


def test_restored_position_keeps_market_key_and_can_close() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper",
        paper_require_fast_exit_liquidity=True,
        paper_max_order_notional=Decimal(20),
    )
    engine = PaperTradingEngine(settings)
    candidate = _candidate(now, ".99", ".84", bid_size="50", ask_size="50")
    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    restored = PaperTradingEngine(settings)
    restored.restore(
        cash=engine.cash,
        realized_pnl=engine.realized_pnl,
        high_water_realized_profit=engine.high_water_realized_profit,
        wins=engine.wins,
        losses=engine.losses,
        fills_today=engine.fills_today,
        orders=list(engine.orders.values()),
        positions=list(engine.positions.values()),
        closed_trades=list(engine.closed_trades),
    )
    assert set(restored.positions) == {"market-1"}

    refreshed_at = now + timedelta(seconds=3)
    refreshed = _candidate(
        refreshed_at, ".99", "1.00", bid_size="50", ask_size="50"
    )
    restored.market_update(
        [refreshed], {refreshed.token_id: refreshed.book}, refreshed_at
    )
    assert restored.account(refreshed_at).open_positions == 0
    assert restored.closed_trades[-1].reason == "full_exit_0.99"


def test_irreversible_value_entry_does_not_require_prefilled_099_buyer() -> None:
    now = datetime(2026, 8, 17, 12, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal("0.5"),
            paper_monotonic_flash_entry=True,
            paper_require_fast_exit_liquidity=True,
            paper_max_order_notional=Decimal(20),
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    assert engine.account(now).open_positions == 1
    position = engine.positions["market-1"]
    assert position.exit_order_price == Decimal("0.99")
    assert position.exit_order_submitted_at == now


def test_entry_above_098_still_requires_prefilled_complete_exit() -> None:
    now = datetime(2026, 8, 17, 12, tzinfo=UTC)
    candidate = _candidate(now, ".97", ".985", bid_size="20", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal("0.5"),
            paper_monotonic_flash_entry=True,
            paper_require_fast_exit_liquidity=True,
            paper_max_order_notional=Decimal(20),
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    assert engine.account(now).open_positions == 0
    assert "fast_exit_liquidity_insufficient" in engine.signals[-1].reasons


def test_fast_exit_rejects_depth_that_cannot_close_complete_position() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".90",
        bid_size="5",
        ask_size="50",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_fast_exit_liquidity=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0


def test_fast_round_trip_rejects_partial_entry_depth() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(
        now,
        ".99",
        ".90",
        bid_size="50",
        ask_size="4",
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_fast_exit_liquidity=True,
        )
    )

    engine.market_update([candidate], {candidate.token_id: candidate.book}, now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0
    assert engine.closed_trades == []


def test_reference_style_allows_cheap_price_gate_but_keeps_confidence_gate() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".79", ".81")
    represented = QuestionTemperatureRange(
        lower=Decimal(24), upper=Decimal(24), unit="C", kind="maximum"
    )
    candidate = replace(
        candidate,
        represented=represented,
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "entry_price_below_reference_style_floor" not in engine.signals[-1].reasons
    assert "high_confidence_confirmation_required" in engine.signals[-1].reasons
    assert "high_confidence_confirmation_required" in engine.signals[-1].reasons


def test_entry_requires_a_fresh_live_order_book() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".95")
    candidate.book.timestamp_ms = int((now - timedelta(seconds=3)).timestamp() * 1000)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "entry_book_stale" in engine.signals[-1].reasons


def test_reference_style_rejects_unconfirmed_high_price_entry() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "high_confidence_confirmation_required" in engine.signals[-1].reasons


def test_reference_flash_entry_uses_direct_monotonic_breach() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(29), upper=Decimal(29), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(30)),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_require_fast_exit_liquidity=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.signals[-1].model_version == engine.model_version


def test_value_lane_crosses_low_ask_only_after_monotonic_breach() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_monotonic_entry_floor=Decimal("0.70"),
            paper_fast_entry_floor=Decimal("0.97"),
            paper_max_value_open_markets=1,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.positions["market-1"].average_entry < Decimal("0.80")


def test_value_lane_accepts_high_confidence_ensemble_confirmation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=False,
            paper_allow_ensemble_confirmation=True,
            paper_ensemble_entry_floor=Decimal("0.70"),
            paper_fast_entry_floor=Decimal("0.97"),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.positions["market-1"].average_entry == Decimal("0.78")


def test_value_lane_limits_open_markets() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    first = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    second = replace(
        first,
        market=first.market.model_copy(
            update={"market_id": "market-value-2", "slug": "paris-value-2"}
        ),
        spec=first.spec.model_copy(update={"market_id": "market-value-2"}),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_monotonic_flash_entry=True,
            paper_monotonic_entry_floor=Decimal("0.70"),
            paper_fast_entry_floor=Decimal("0.97"),
            paper_max_open_markets=10,
            paper_max_value_open_markets=1,
        )
    )

    engine.cycle([first, second], now)

    assert engine.account(now).open_positions == 1


def test_anomaly_lane_rests_small_maker_bid_after_irreversible_breach() -> None:
    now = datetime(2026, 8, 16, 10, 51, 20, tzinfo=UTC)
    candidate = _candidate(now, ".56", ".99", bid_size="40", ask_size="40")
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
            paper_monotonic_correction_buffer=Decimal(0),
            paper_anomaly_entry_floor=Decimal("0.50"),
            paper_anomaly_entry_ceiling=Decimal("0.70"),
            paper_anomaly_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    orders = [order for order in engine.orders.values() if order.status == "OPEN"]
    assert len(orders) == 1
    assert orders[0].limit_price == Decimal("0.57")
    assert orders[0].aggressive_after is None
    assert engine.account(now).reserved_for_orders <= Decimal(10)
    assert engine.account(now).open_positions == 0

    fill_at = now + timedelta(seconds=1)
    engine.market_update(
        [candidate],
        {candidate.token_id: candidate.book},
        fill_at,
        [MarketTrade("no", Decimal("0.57"), Decimal(100), "SELL", fill_at)],
    )

    assert engine.account(fill_at).open_positions == 1
    assert engine.positions["market-1"].cost_basis <= Decimal(10)


def test_monotonic_only_mode_rejects_ensemble_confirmation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0
    assert "monotonic_confirmation_required" in engine.signals[-1].reasons


def test_reference_style_accepts_unanimous_three_model_ensemble() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 1
    assert engine.signals[-1].model_probability > Decimal("0.995")
    assert (
        engine.signals[-1].model_version
        == "open-meteo-icon-gefs-ecmwf-weathernext-v2"
    )


def test_fresh_ensemble_can_use_last_valid_observation_within_one_hour() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 1


def test_high_confidence_forecast_crosses_097_ask_without_prefilled_099_buyer() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".95", ".97", bid_size="20", ask_size="20")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=False,
            paper_require_fast_exit_liquidity=False,
            paper_forecast_flash_entry=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.positions["market-1"].average_entry == Decimal("0.97")


def test_negative_value_signal_remains_blocked_after_reference_style_relaxation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(26),) * 66
            + (Decimal(24),) * 53,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_require_monotonic_confirmation=False,
            paper_require_fast_exit_liquidity=False,
            paper_forecast_flash_entry=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0
    assert "non_positive_expected_value" in engine.signals[-1].reasons


def test_ensemble_entry_waits_for_market_local_window() -> None:
    now = datetime(2026, 8, 7, 6, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_forecast_min_local_hour_maximum=10,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "ensemble_local_entry_window_not_open" in engine.signals[-1].reasons


def test_maximum_ensemble_entry_opens_at_reference_local_hour() -> None:
    # 08:00 UTC is 10:00 in Paris: the maximum-market reference window opens.
    now = datetime(2026, 8, 7, 8, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 1


def test_minimum_ensemble_entry_uses_early_reference_local_hour() -> None:
    # 00:00 UTC is 02:00 in Paris: minimum markets use the earlier clock.
    now = datetime(2026, 8, 7, 0, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(12), upper=Decimal(12), unit="C", kind="minimum"
        ),
        extrema=replace(candidate.extrema, minimum_celsius=Decimal(15)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.4"),
        ),
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 1


def test_daily_entry_limit_counts_active_entry_orders() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    first = _candidate(now, ".94", ".95")
    second = replace(
        first,
        market=first.market.model_copy(
            update={"market_id": "market-2", "slug": "paris-23-below-2"}
        ),
        spec=first.spec.model_copy(update={"market_id": "market-2"}),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_max_open_markets=10,
            paper_daily_entry_limit=1,
        )
    )

    engine.cycle([first, second], now)

    active_entries = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status == "OPEN"
    ]
    assert len(active_entries) == 1


def test_paper_engine_crosses_ask_after_short_maker_window() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    engine.cycle([_candidate(now, ".95", ".97")], now)

    fill_time = now + timedelta(seconds=12)
    engine.cycle([_candidate(fill_time, ".95", ".97")], fill_time)

    assert engine.account(fill_time).open_positions == 1
    assert engine.account(fill_time).fills_today == 1
    position = engine.positions["market-1"]
    assert position.average_entry > Decimal("0.97")
    assert position.cost_basis <= Decimal(12)


def test_paper_engine_can_trade_monotonically_certain_yes_outcome() -> None:
    now = datetime(2026, 8, 8, 8, tzinfo=UTC)
    base = _candidate(now, ".94", ".96")
    yes_book = LocalOrderBook("yes")
    yes_book.apply(
        {
            "event_type": "book",
            "asset_id": "yes",
            "bids": [{"price": ".94", "size": "20"}],
            "asks": [{"price": ".96", "size": "20"}],
            "hash": "yes-book",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    candidate = replace(
        base,
        represented=QuestionTemperatureRange(
            lower=Decimal(22), upper=None, unit="C", kind="maximum"
        ),
        extrema=replace(base.extrema, maximum_celsius=Decimal(25)),
        token_id="yes",
        book=yes_book,
        outcome="Yes",
    )
    engine = PaperTradingEngine(Settings(execution_mode="paper"))

    engine.cycle([candidate], now)

    open_orders = [order for order in engine.orders.values() if order.status == "OPEN"]
    assert len(open_orders) == 1
    assert open_orders[0].outcome == "Yes"


def test_profit_scales_deploy_limit_and_reserve_70_30() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    engine.cash = Decimal(310)
    engine.realized_pnl = Decimal(10)
    engine.high_water_realized_profit = Decimal(10)
    account = engine.account(now)
    assert account.deploy_limit == Decimal(127)
    assert account.reserve == Decimal(33)
    assert account.unallocated_cash == Decimal(150)
    assert engine._max_order_notional() == Decimal(13)
