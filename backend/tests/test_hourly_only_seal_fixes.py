"""Regression cover for the Seattle 2026-09-02 hourly-band seal failure.

The engine sealed "No" on a 68-69F band from continuous secondary feeds
(synoptic_data + twc_currents_on_demand) reading 69.8F, while the market's
own hourly view never left 69 and resolved YES. These tests lock in:

  1. a market that settles on the hourly view can only be sealed by the
     contractual, hourly-filtered feed -- never by a secondary one;
  3. the hold-to-resolution lane demands that contractual seal for such a
     market rather than committing capital to settlement on a secondary one;
  4. a seal that rests only on secondary feeds may not enter against a market
     pricing the outcome near zero.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import _candidate

from weather_trader.config import Settings
from weather_trader.paper import PaperTradingEngine
from weather_trader.signals.temperature_market import QuestionTemperatureRange

_BETWEEN_68_69_F = QuestionTemperatureRange(
    lower=Decimal(68), upper=Decimal(69), unit="F", kind="maximum"
)


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_first_mover_single_source_confirmation_seconds": 0,
        "paper_require_primary_source_confirmation": True,
        "paper_require_monotonic_confirmation": True,
        "paper_monotonic_flash_entry": True,
        "paper_first_mover_secondary_enabled": True,
        "paper_first_mover_single_source_enabled": True,
        "paper_first_mover_max_observation_lag_seconds": 900,
        "paper_monotonic_entry_floor": Decimal("0.001"),
        "paper_anomaly_entry_floor": Decimal("0.001"),
        "paper_quarantined_station_ids": "",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _seattle_candidate(
    now: datetime,
    bid: str,
    ask: str,
    *,
    hourly_data_only: bool,
    secondary_max_c: Decimal = Decimal(25),
    primary_max_c: Decimal = Decimal(20),
    resolution_basis_conflict: bool = False,
):
    candidate = _candidate(now, bid, ask, bid_size="200", ask_size="200")
    spec = candidate.spec.model_copy(
        update={
            "station_id": "KSEA",
            "city": "Seattle",
            "unit": "F",
            "resolution_source": "https://www.weather.gov/wrh/timeseries?site=ksea",
            "hourly_data_only": hourly_data_only,
            "resolution_basis_conflict": resolution_basis_conflict,
        }
    )
    synoptic = replace(
        candidate.extrema,
        station_id="KSEA",
        maximum_celsius=secondary_max_c,
        minimum_celsius=Decimal(12),
        latest_observed_at=now - timedelta(seconds=120),
        latest_received_at=now,
        latest_source="synoptic_data",
    )
    twc = replace(synoptic, latest_source="twc_currents_on_demand")
    return replace(
        candidate,
        market=candidate.market.model_copy(
            update={
                "question": (
                    "Will the highest temperature in Seattle be between "
                    "68-69°F on September 2?"
                )
            }
        ),
        spec=spec,
        represented=_BETWEEN_68_69_F,
        extrema=synoptic,
        secondary_extrema=(synoptic, twc),
        primary_extrema=replace(synoptic, maximum_celsius=primary_max_c),
    )


def test_hourly_only_band_rejects_a_secondary_only_seal() -> None:
    now = datetime(2026, 8, 7, 18, 0, tzinfo=UTC)
    engine = PaperTradingEngine(_settings())

    engine.cycle(
        [_seattle_candidate(now, ".89", ".90", hourly_data_only=True)], now
    )

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "hourly_only_market_requires_contractual_seal" in signal.reasons
    assert "monotonic_confirmation_required" in signal.reasons
    assert engine.account(now).open_positions == 0


def test_basis_conflict_flag_alone_also_withholds_the_secondary_seal() -> None:
    now = datetime(2026, 8, 7, 18, 0, tzinfo=UTC)
    engine = PaperTradingEngine(_settings())

    engine.cycle(
        [
            _seattle_candidate(
                now,
                ".85",
                ".90",
                hourly_data_only=False,
                resolution_basis_conflict=True,
            )
        ],
        now,
    )

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "hourly_only_market_requires_contractual_seal" in signal.reasons
    assert engine.account(now).open_positions == 0


def test_contractual_seal_still_enters_the_same_hourly_only_band() -> None:
    now = datetime(2026, 8, 7, 18, 0, tzinfo=UTC)
    engine = PaperTradingEngine(_settings())

    # Same market, but now the contractual (already hourly-filtered upstream)
    # feed itself has crossed the band: the fix must not block this.
    candidate = _seattle_candidate(
        now, ".89", ".90", hourly_data_only=True, primary_max_c=Decimal(25)
    )
    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert "hourly_only_market_requires_contractual_seal" not in signal.reasons
    assert signal.allowed is True
    assert engine.account(now).open_positions == 1


def test_non_hourly_band_still_accepts_a_secondary_seal() -> None:
    now = datetime(2026, 8, 7, 18, 0, tzinfo=UTC)
    engine = PaperTradingEngine(_settings())

    engine.cycle(
        [_seattle_candidate(now, ".89", ".90", hourly_data_only=False)], now
    )

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.first_mover_tier == "two_source"
    assert engine.account(now).open_positions == 1


def test_secondary_seal_may_not_enter_against_a_near_zero_market() -> None:
    now = datetime(2026, 8, 7, 18, 0, tzinfo=UTC)
    engine = PaperTradingEngine(
        _settings(paper_monotonic_min_market_agreement_price=Decimal("0.10"))
    )

    engine.cycle(
        [_seattle_candidate(now, ".03", ".04", hourly_data_only=False)], now
    )

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "monotonic_entry_contradicts_market_consensus" in signal.reasons
    assert engine.account(now).open_positions == 0


def test_market_divergence_gate_can_be_disabled() -> None:
    now = datetime(2026, 8, 7, 18, 0, tzinfo=UTC)
    engine = PaperTradingEngine(
        _settings(paper_monotonic_min_market_agreement_price=Decimal(0))
    )

    engine.cycle(
        [_seattle_candidate(now, ".03", ".04", hourly_data_only=False)], now
    )

    signal = engine.signals[-1]
    assert "monotonic_entry_contradicts_market_consensus" not in signal.reasons
