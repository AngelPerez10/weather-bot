from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from paper_engine_helpers import (
    _VETO_REASON,
    _WARM_MEMBERS,
    _candidate,
    _exact_bucket_yes_candidate,
    _first_mover_single_source_candidate,
    _first_mover_single_source_settings,
    _forecast_exit_settings,
    _forecast_yes_candidate,
    _minimum_no_candidate,
    _off_track_exit_settings,
    _threshold_no_candidate,
    _wide_book_probabilistic_candidate,
    replace_settings,
)

from weather_trader.config import Settings
from weather_trader.paper import (
    PaperCandidate,
    PaperTradingEngine,
)
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
)
from weather_trader.weather import EnsembleExtremeForecast


def test_observation_only_strategy_rejects_ensemble_without_threshold_cross() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    candidate = _candidate(now, ".89", ".90", ask_size="100")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(29), upper=Decimal(29), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(27)),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(27),) * 119,
            member_minima_celsius=(Decimal(15),) * 119,
            model_count=3,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_allow_ensemble_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert "monotonic_confirmation_required" in engine.signals[-1].reasons


def test_value_lane_accepts_high_confidence_ensemble_confirmation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".78", bid_size="20", ask_size="20")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_allow_ensemble_confirmation=True,
            paper_ensemble_entry_floor=Decimal("0.70"),
            paper_fast_entry_floor=Decimal("0.97"),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.positions["market-1"].average_entry == Decimal("0.788580")


def test_monotonic_only_mode_rejects_ensemble_confirmation() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_probabilistic_entry_enabled=False,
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
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 1
    assert engine.signals[-1].model_probability > Decimal("0.995")
    assert engine.signals[-1].model_version == "open-meteo-icon-gefs-ecmwf-weathernext-v2"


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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )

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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_fast_exit_liquidity=False,
            paper_forecast_flash_entry=True,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    assert engine.account(now).open_orders == 0
    assert engine.positions["market-1"].average_entry == Decimal("0.971455")


def test_ensemble_entry_waits_for_market_local_window() -> None:
    now = datetime(2026, 8, 7, 6, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_forecast_min_local_hour_maximum=10,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 0
    assert "ensemble_local_entry_window_not_open" in engine.signals[-1].reasons


def test_maximum_ensemble_entry_opens_at_reference_local_hour() -> None:
    # 12:00 UTC is 14:00 in Paris: the maximum-market reference window opens
    # (raised 10 -> 14 local 2026-09-08, see paper_forecast_min_local_hour_
    # maximum's docstring). A 2-point band, not an exact-equality bucket, so
    # this exercises only the general forecast-window gate under test, not
    # the later, stricter exact-bucket floor added 2026-09-07 (see
    # test_exact_bucket_probabilistic_entry_waits_for_the_extreme_window).
    now = datetime(2026, 8, 7, 12, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(27), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 1


def test_city_local_peak_window_is_a_ranking_bonus_not_an_entry_gate() -> None:
    peak_time = datetime(2026, 8, 7, 12, 30, tzinfo=UTC)  # 14:30 in Paris
    off_peak_time = datetime(2026, 8, 7, 21, 0, tzinfo=UTC)  # 23:00 in Paris
    candidate = _candidate(peak_time, ".97", ".98")

    assert PaperTradingEngine._local_time_priority(candidate, peak_time) == Decimal("0.16")
    assert PaperTradingEngine._local_time_priority(candidate, off_peak_time) == Decimal(0)

    minimum = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(12), upper=Decimal(12), unit="C", kind="minimum"
        ),
    )
    dawn = datetime(2026, 8, 7, 3, 0, tzinfo=UTC)  # 05:00 in Paris
    assert PaperTradingEngine._local_time_priority(minimum, dawn) == Decimal("0.16")


def test_minimum_ensemble_entry_uses_early_reference_local_hour() -> None:
    # 00:00 UTC is 02:00 in Paris: minimum markets use the earlier clock. A
    # 2-point band, not an exact-equality bucket, so this exercises only the
    # general forecast-window gate under test, not the later, stricter
    # exact-bucket floor added 2026-09-07 (see
    # test_exact_bucket_probabilistic_entry_waits_for_the_extreme_window).
    now = datetime(2026, 8, 7, 0, tzinfo=UTC)
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(12), upper=Decimal(13), unit="C", kind="minimum"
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
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_orders == 1


def test_probabilistic_entry_stays_blocked_without_flow_evidence_when_lane_off() -> None:
    """A forecast-confirmed, non-sealed candidate needs the probabilistic lane.

    Requiring rapid-exit book readiness without any observed buy flow,
    first-mover report or passive-burst confirmation must still reject this
    candidate when the probabilistic lane is explicitly disabled, exactly as
    it did before that lane existed.
    """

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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=False,
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    assert engine.account(now).open_orders == 0


def test_probabilistic_entry_lane_fires_at_moderate_confidence_not_near_certainty() -> None:
    """2026-09-04: every other lane requires ~99%+ before it acts, which means
    every fill only ever happens once the market already agrees -- diagnosed
    the same day as a resting bid pinned at its own price ceiling for 10+
    hours with zero fills, competing against patient capital in an
    already-decided book. This lane exists to act earlier, on the forecast's
    own speed advantage, before the market has repriced. At the moderate
    default (80% probability floor, 5% minimum edge) a genuinely uncertain
    82%-confidence forecast at a 70c ask -- which the strict 99.5% lanes
    would refuse outright -- must be authorized.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".67", ".70", bid_size="20", ask_size="20")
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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 150 + (Decimal(26),) * 32,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    # The moderate confidence band this lane exists for -- nowhere near the
    # 99.5% every other lane requires.
    assert Decimal("0.80") <= signal.model_probability < Decimal("0.90")
    assert signal.probabilistic_entry is True
    assert signal.allowed is True

    # The same candidate, with the general/strict gates' 99%+ style floor,
    # must stay refused -- proving this is the probabilistic lane's own,
    # deliberately lower bar doing the work, not an accidental loosening of
    # the shared gates every other lane still relies on.
    strict_engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_max_order_notional=Decimal(10),
            paper_probabilistic_entry_min_probability=Decimal("0.90"),
        )
    )
    strict_engine.cycle([candidate], now)
    assert strict_engine.signals[-1].allowed is False

    # 2026-11-23: the same forecast built by the NBM fallback must clear the
    # fallback's own, stricter floor (0.97 by default) -- and nothing else
    # about the decision may change: with that floor lowered it is allowed.
    nbm_candidate = replace(candidate, forecast=replace(candidate.forecast, source="nbm"))
    nbm_settings = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": False,
        "paper_require_rapid_exit_book": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_max_order_notional": Decimal(10),
    }
    nbm_engine = PaperTradingEngine(Settings(**nbm_settings))
    nbm_engine.cycle([nbm_candidate], now)
    assert nbm_engine.signals[-1].allowed is False
    lenient_nbm_engine = PaperTradingEngine(
        Settings(**nbm_settings, paper_nbm_entry_min_probability=Decimal("0.80"))
    )
    lenient_nbm_engine.cycle([nbm_candidate], now)
    assert lenient_nbm_engine.signals[-1].allowed is True


def test_probabilistic_entry_lane_fires_despite_the_mandatory_monotonic_gate() -> None:
    """The 2026-09-01 case: paper_require_monotonic_confirmation defaults to
    True (closing the general forecast-only lane), but the reference trader
    keeps entering on an unsealed-but-unanimous forecast at 93-99c. Enabling
    this narrow, separately-capped lane must still admit that shape even
    with the mandatory gate on -- it is not the same lane being reopened.
    """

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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=True,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_high_confidence_multiplier=Decimal(1),
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1
    position = engine.positions["market-1"]
    notional = position.shares * position.average_entry
    assert notional <= Decimal(10) + Decimal("0.01")
    assert engine.signals[-1].probabilistic_entry is True


def test_a_forecast_position_is_not_cut_by_price_while_the_weather_still_allows_it() -> None:
    """Beijing 2026-09-06: the 12-point drawdown stop cut a winning bet.

    Entry 0.904, exit 0.77 at -15.85%, while the observed maximum was 31C
    against a 32C strike -- the outcome was still perfectly reachable and the
    book itself still priced it around 0.745. `paper_probabilistic_entry_max_
    drawdown` now defaults to 0 so ordinary price swings no longer realise a
    loss on a live thesis; only the deep absolute floor remains.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1
    assert engine.signals[-1].probabilistic_entry is True

    # A 19-point slide -- far past the retired 12-point band -- with the
    # station reading unchanged and the outcome still reachable.
    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        engine.cycle([_forecast_yes_candidate(later, ".77", ".78")], later)

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_a_forecast_position_is_closed_once_the_reading_kills_the_outcome() -> None:
    """The replacement for the price stop: exit on the thermometer.

    Once the station has recorded a maximum above the strike, "23C or below"
    can never come back, so there is nothing left to hold for.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    # 25C recorded: the question is now unreachable, whatever the book says.
    later = now + timedelta(seconds=30)
    engine.cycle(
        [_forecast_yes_candidate(later, ".90", ".91", observed_maximum=25)], later
    )

    assert engine.account(later).open_positions == 0
    assert engine.closed_trades[-1].reason == "forecast_invalidated_exit"
    assert engine.closed_trades[-1].exit_price == Decimal("0.90")


def test_a_forecast_position_bridges_a_liquidity_crash_the_forecast_still_supports() -> None:
    """Shanghai 2026-09-06 (`4207539`, the 25C minimum-bucket "No"): entered
    at 0.80 on the probabilistic lane, the daily low sat at 26C the whole
    time -- never contradicting the bet -- yet a single thin, illiquid book
    crashed the bid to 0.24 and held it there for the full 45s confirmation
    window, a 52-second round trip to a near-total loss on pure order-book
    noise. `data_still_supports_entry` only ever protects a monotonic-
    confirmed entry, so a probabilistic entry had zero shield from this. The
    forecast-side counterpart must bridge it here: price crashes well past
    the absolute stop floor, but the ensemble the entry itself relied on
    still says the outcome is reachable.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    # Bid crashes to 0.20 -- well past the 0.50 absolute stop floor -- and
    # stays there past the 10s confirmation window. Station reading and
    # forecast are both unchanged from entry.
    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        engine.cycle([_forecast_yes_candidate(later, ".20", ".22")], later)

    assert engine.account(now).open_positions == 1
    assert not engine.closed_trades


def test_a_forecast_position_still_stops_out_once_the_forecast_itself_weakens() -> None:
    """The bridge above is not a blanket exemption: it only holds while the
    same ensemble that authorized entry still clears the lane's own
    confirmation bar (`paper_probabilistic_entry_min_probability`, 0.80
    default). If the forecast itself has since turned against the position
    -- even though the station reading has not yet made it outright
    impossible -- a crashed, sustained price still stops it out.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(_forecast_exit_settings())

    engine.cycle([_forecast_yes_candidate(now, ".955", ".965")], now)
    assert engine.account(now).open_positions == 1

    for offset in (4, 20, 60):
        later = now + timedelta(seconds=offset)
        weakened = replace(
            _forecast_yes_candidate(later, ".20", ".22"),
            forecast=EnsembleExtremeForecast(
                station_id="LFPB",
                local_date=date(2026, 8, 7),
                generated_at=later,
                # Only ~18% of members now stay at/under the 23C strike --
                # well below the 0.80 confirmation bar -- while the
                # station's own reading (observed_maximum stays at the
                # default 20C) still has not made the outcome impossible.
                member_maxima_celsius=(Decimal(20),) * 32 + (Decimal(25),) * 150,
                member_minima_celsius=(Decimal(12),) * 182,
                model_count=4,
                bias_celsius=Decimal("0.2"),
            ),
        )
        engine.cycle([weakened], later)

    assert engine.account(now).open_positions == 0
    assert engine.closed_trades[-1].reason == "stop_loss_protective_exit"


def test_probabilistic_lane_waives_book_speed_gates_like_the_reference_trader() -> None:
    """The reference trader holds thin, wide overnight books for up to an hour.

    With paper_require_rapid_exit_book on and a wide spread, the fast-flip book
    gate would reject this forecast-confidence entry. The book-gate waiver
    (default on) lets it through the same way the sealed hold-to-resolution
    lane does; turning the waiver off restores the rejection.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    base = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": True,
        "paper_require_rapid_exit_book": True,
        "paper_require_fast_exit_path": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_max_order_notional": Decimal(10),
    }

    waived = PaperTradingEngine(Settings(**base))
    waived.cycle([_wide_book_probabilistic_candidate(now)], now)
    assert waived.account(now).open_positions == 1
    assert waived.signals[-1].probabilistic_entry is True

    strict = PaperTradingEngine(
        Settings(**base, paper_probabilistic_entry_waive_book_gates=False)
    )
    strict.cycle([_wide_book_probabilistic_candidate(now)], now)
    assert strict.account(now).open_positions == 0
    assert "fast_exit_path_not_ready" in strict.signals[-1].reasons


def test_probabilistic_lane_tolerates_a_wider_spread_than_a_fast_flip_entry() -> None:
    """The reference trader's overnight fills sit on 3-5c books.

    A 4c spread trips paper_max_entry_spread (2c) and would reject a fast-flip
    entry, but the probabilistic lane -- held toward resolution, bounded by the
    per-lane drawdown stop -- accepts it up to paper_probabilistic_entry_max_spread.
    Setting that ceiling back to the fast-flip limit restores the rejection.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    base = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_max_order_notional": Decimal(10),
    }

    wide = PaperTradingEngine(Settings(**base))
    wide.cycle([_wide_book_probabilistic_candidate(now, ".925", ".965")], now)
    assert wide.account(now).open_positions == 1
    assert wide.signals[-1].probabilistic_entry is True

    narrowed = PaperTradingEngine(
        Settings(**base, paper_probabilistic_entry_max_spread=Decimal("0.02"))
    )
    narrowed.cycle([_wide_book_probabilistic_candidate(now, ".925", ".965")], now)
    assert narrowed.account(now).open_positions == 0
    assert "spread_too_wide" in narrowed.signals[-1].reasons


def test_probabilistic_entry_takes_the_ask_instead_of_resting_a_maker_bid() -> None:
    """An authorised probabilistic signal on a thin book must not sit as a
    passive maker bid that expires unfilled -- the reference trader crosses
    the spread and holds. With the taker lane off it rests as an order; with
    it on (default) it opens a position immediately at the ask.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    base = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_max_order_notional": Decimal(10),
        "paper_fast_exit_min_probability": Decimal("0.999"),
    }
    # No 0.99 bid wall (bid at .95) so fast_exit_ready is false.
    cand = _wide_book_probabilistic_candidate(now, ".95", ".965")

    taker = PaperTradingEngine(Settings(**base, paper_forecast_flash_entry=True))
    taker.cycle([cand], now)
    assert taker.account(now).open_positions == 1
    assert taker.account(now).open_orders == 0
    assert taker.signals[-1].probabilistic_entry is True

    maker_only = PaperTradingEngine(
        Settings(
            **base,
            paper_probabilistic_entry_taker=False,
            paper_forecast_flash_entry=False,
        )
    )
    maker_only.cycle([cand], now)
    assert maker_only.account(now).open_positions == 0
    assert maker_only.account(now).open_orders == 1


def test_maximum_forecast_entry_stays_closed_before_local_midmorning() -> None:
    """A pre-dawn "highest temperature" forecast is a guess, not yet a fact.

    Madrid at 05:34 local produced exactly this: model_probability 0.997
    against a market pricing 0.26-0.29, i.e. the crowd betting heavily
    against the model. 1,074 matched reference buys on "highest" markets
    back this floor -- 01:00-07:00 local totals 9 entries combined, while
    10:00-16:00 each hold 80-180.
    """

    now = datetime(2026, 8, 30, 3, 30, tzinfo=UTC)  # 05:30 Europe/Madrid
    candidate = _candidate(now, ".26", ".29", bid_size="20", ask_size="20")
    candidate = replace(
        candidate,
        spec=candidate.spec.model_copy(update={"station_id": "LEMD", "timezone": "Europe/Madrid"}),
        represented=QuestionTemperatureRange(
            lower=Decimal(33), upper=Decimal(33), unit="C", kind="maximum"
        ),
        extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(16),
            latest_received_at=now - timedelta(minutes=5),
        ),
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(16),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=5),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LEMD",
            local_date=date(2026, 8, 30),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(10),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
    )
    engine = PaperTradingEngine(settings)
    engine.cycle([candidate], now)
    blocked = engine.signals[-1]
    assert blocked.allowed is False
    assert "ensemble_local_entry_window_not_open" in blocked.reasons

    # 15:30 Europe/Madrid: past both the general window (raised 10 -> 14
    # local 2026-09-08) and this exact-equality bucket's own, later floor
    # (15:00 local, see paper_probabilistic_entry_exact_bucket_min_local_
    # hour_maximum).
    later = now.replace(hour=13, minute=30)
    candidate_afternoon = replace(
        candidate,
        extrema=replace(candidate.extrema, latest_received_at=later - timedelta(minutes=5)),
        primary_extrema=replace(
            candidate.primary_extrema,
            latest_received_at=later,
            latest_observed_at=later - timedelta(minutes=5),
        ),
        forecast=replace(candidate.forecast, generated_at=later),
    )
    engine_afternoon = PaperTradingEngine(settings)
    engine_afternoon.cycle([candidate_afternoon], later)
    allowed = engine_afternoon.signals[-1]
    assert "ensemble_local_entry_window_not_open" not in allowed.reasons


def test_ensemble_sanity_veto_blocks_a_single_source_reading_the_forecast_rejects() -> None:
    # Models put the day's high at 20C -> "23C or below" is what they expect,
    # so the NO thesis (it will exceed 23) is the unlikely one. The lone fresh
    # secondary claiming 25C is exactly the KAUS-style data error to withhold.
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(20),) * 182
    )
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is False
    assert _VETO_REASON in signal.reasons
    assert signal.model_probability == Decimal("0.997")  # gate not the blocker
    assert engine.account(now).open_positions == 0


def test_ensemble_sanity_veto_stays_out_of_the_way_when_the_forecast_agrees() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(30),) * 182
    )
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.first_mover_tier == "single_source"
    assert signal.allowed is True


def test_ensemble_sanity_veto_does_nothing_without_a_forecast() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(now, member_maxima=None)
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.allowed is True


def test_ensemble_sanity_veto_can_be_disabled() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(20),) * 182
    )
    engine = PaperTradingEngine(
        _first_mover_single_source_settings(paper_forecast_sanity_veto_enabled=False)
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.allowed is True


def test_ensemble_sanity_veto_needs_a_thick_enough_ensemble_to_judge() -> None:
    now = datetime(2026, 8, 20, 17, 10, 40, tzinfo=UTC)
    # Only 10 members -- below paper_forecast_sanity_veto_min_members.
    candidate = _first_mover_single_source_candidate(
        now, member_maxima=(Decimal(20),) * 10
    )
    engine = PaperTradingEngine(_first_mover_single_source_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert _VETO_REASON not in signal.reasons
    assert signal.allowed is True


def test_probabilistic_entry_stays_blocked_when_market_disagrees_with_model() -> None:
    """The Madrid/Houston shape: model confident, market pricing the opposite.

    Madrid (0.31) and Houston (0.14) both cleared every other gate and were
    still wrong -- the market was already saying so. The floor exists
    precisely to keep a confident-but-mistaken forecast from buying into
    that disagreement again.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".28", ".30", bid_size="20", ask_size="20")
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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_min_ask_price=Decimal("0.70"),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0


def test_probabilistic_entry_allowed_at_reference_style_price() -> None:
    """The Denver shape: a real reference-trader trade at 0.77, closed at 0.99.

    This is the concrete evidence the 0.70 floor is calibrated against, not
    an arbitrary number -- a $1,050 buy at 0.77 that the reference trader
    actually made and closed for a full win.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".76", ".77", bid_size="20", ask_size="20")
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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_min_ask_price=Decimal("0.70"),
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 1


def test_exact_bucket_probabilistic_entry_waits_for_the_extreme_window() -> None:
    """Seoul, Beijing, Qingdao (x2), Moscow, London and Munich (2026-09-07)
    all lost the same way the day the probabilistic lane's capital was
    raised: an exact-equality bucket ("exactly N degrees") entered mid-
    morning/midday, well before the day's real extreme, on the lane's
    moderate 80% forecast bar -- a band only needs the day headed the right
    direction, but an exact bucket needs the extreme to land on one specific
    number. The general forecast-window gate (10:00 local for "maximum")
    was already open, so it alone cannot prevent this -- an exact bucket
    needs its own, later floor.
    """

    now = datetime(2026, 8, 7, 8, tzinfo=UTC)  # 10:00 in Paris
    candidate = _candidate(now, ".94", ".96")
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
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
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_forecast_flash_entry=False,
        )
    )

    engine.cycle([candidate], now)
    assert engine.account(now).open_orders == 0
    assert "exact_bucket_extreme_window_not_open" in engine.signals[-1].reasons

    # Past the exact-bucket floor (15:00 local for "maximum"), the identical
    # candidate (with fresh weather/forecast timestamps) is authorized.
    later = now + timedelta(hours=7)  # 17:00 in Paris
    fresh_extrema = replace(
        candidate.extrema, latest_received_at=later, latest_observed_at=later
    )
    later_candidate = replace(
        candidate,
        book=_candidate(later, ".94", ".96").book,
        extrema=fresh_extrema,
        primary_extrema=fresh_extrema,
        forecast=replace(candidate.forecast, generated_at=later),
    )
    engine.cycle([later_candidate], later)
    assert engine.account(later).open_orders == 1


def test_forecast_entry_waits_until_the_station_has_left_the_extreme() -> None:
    """Munich 2026-09-12: bought 'exactly 22C' Yes while the reading was 22C;
    it printed 23C 24 minutes later and the stake went to 0.001. Chicago the
    same afternoon: '86-87F' No at 14:42 local, still warming, max landed on
    87.1. The clock window was open; the thermometer said the extreme had not
    passed. Every forecast-only entry now waits for the reversal."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_extreme_reversal_enabled=True,
        # Exercises the reversal gate on the Munich shape, which the lane no
        # longer buys by default (2026-11-29).
        paper_probabilistic_exact_bucket_yes_enabled=True,
    )
    # 13:56Z = 15:56 in Europe/Paris, past the 15h exact-bucket hour floor.
    now = datetime(2026, 8, 7, 13, 56, tzinfo=UTC)

    engine = PaperTradingEngine(settings)
    engine.cycle([_exact_bucket_yes_candidate(now, Decimal(22))], now)
    assert engine.account(now).open_positions == 0
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons

    # A single cooler reading is not a reversal yet: the hold timer starts.
    engine.cycle([_exact_bucket_yes_candidate(now, Decimal(21))], now)
    assert engine.account(now).open_positions == 0
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons

    # Back on the number: the timer resets, so an old cool reading cannot count.
    later = now + timedelta(minutes=20)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(22))], later)
    later = later + timedelta(minutes=15)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert engine.account(later).open_positions == 0

    # 30 minutes clear of the extreme: the peak is behind us, the entry is allowed.
    later = later + timedelta(minutes=30)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert "extreme_not_yet_passed" not in engine.signals[-1].reasons
    assert engine.account(later).open_positions == 1


def test_no_bet_is_vetoed_when_the_station_hit_the_bin_this_week() -> None:
    """Panama 2026-09-12: the ensemble said 98% 'stays under 33C' while MPMG
    had printed 34C four days earlier. A forecast that confident against the
    station's own recent week does not earn a forecast-lane entry; only a
    sealed reading may take that side."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_recent_history_days=7,
    )
    now = datetime(2026, 8, 7, 16, tzinfo=UTC)
    week = tuple(
        (date(2026, 8, 6) - timedelta(days=i), Decimal(m), Decimal(26))
        for i, m in enumerate((31, 32, 31, 34, 32, 31, 30))
    )

    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, week)], now)
    assert engine.account(now).open_positions == 0
    assert "recent_history_contradicts_forecast" in engine.signals[-1].reasons

    # Same week without the 34C day: the veto has nothing to say.
    calm = tuple((d, Decimal(31), lo) for d, _, lo in week)
    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, calm)], now)
    assert "recent_history_contradicts_forecast" not in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 1

    # Only the configured window counts: the 34C day is the 4th newest, so a
    # 3-day window ignores it.
    engine = PaperTradingEngine(replace_settings(settings, paper_probabilistic_recent_history_days=3))
    engine.cycle([_threshold_no_candidate(now, week)], now)
    assert "recent_history_contradicts_forecast" not in engine.signals[-1].reasons


def test_forecast_lane_is_vetoed_once_observations_have_proven_the_ensemble_wrong() -> None:
    """Warsaw 2026-09-13: members said the minimum would be 11-13C, the
    airport already read 7C, and the lane still bought '5C or below' No at
    99.7%. Members the running minimum has already undercut cannot be right;
    past a quarter of them, the forecast is not tracking the day."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
    )
    now = datetime(2026, 8, 7, 4, tzinfo=UTC)  # 06:00 local, past the minimum hour floor
    warm_members = (Decimal(11),) * 90 + (Decimal(12),) * 60 + (Decimal(13),) * 32

    engine = PaperTradingEngine(settings)
    engine.cycle([_minimum_no_candidate(now, warm_members, Decimal(7))], now)
    assert "ensemble_off_track_vs_observations" in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 0

    # The same ensemble with the running minimum still above every member's
    # forecast (nothing beaten yet) is trusted.
    engine = PaperTradingEngine(settings)
    engine.cycle([_minimum_no_candidate(now, warm_members, Decimal(13))], now)
    assert "ensemble_off_track_vs_observations" not in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 1

    # A minority of members already beaten (10% said 9C, it is 7C) is normal
    # spread, not a broken forecast.
    mixed = (Decimal(6),) * 164 + (Decimal(9),) * 18
    engine = PaperTradingEngine(settings)
    engine.cycle([_minimum_no_candidate(now, mixed, Decimal(7))], now)
    assert "ensemble_off_track_vs_observations" not in engine.signals[-1].reasons


def test_an_open_forecast_position_is_sold_once_observations_disprove_its_forecast() -> None:
    """Atlanta 2026-11-24: an hour after entry the station had beaten the
    members and the off-track check fired, but it only blocked new entries;
    the open No rode to settlement and lost the whole stake (-$10.24)."""

    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(_off_track_exit_settings())
    engine.cycle([_minimum_no_candidate(now, _WARM_MEMBERS, Decimal(13))], now)
    assert engine.account(now).open_positions == 1

    later = now + timedelta(minutes=5)
    engine.cycle(
        [_minimum_no_candidate(later, _WARM_MEMBERS, Decimal(7), bid=".78", ask=".80")], later
    )

    assert engine.account(later).open_positions == 0
    trade = engine.closed_trades[-1]
    assert trade.reason == "forecast_off_track_exit"
    assert trade.exit_price == Decimal(".78")


def test_the_off_track_exit_rests_at_its_floor_instead_of_dumping_into_an_air_pocket() -> None:
    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(_off_track_exit_settings())
    engine.cycle([_minimum_no_candidate(now, _WARM_MEMBERS, Decimal(13))], now)
    entry = engine.positions["market-1"].average_entry

    later = now + timedelta(minutes=5)
    engine.cycle(
        [_minimum_no_candidate(later, _WARM_MEMBERS, Decimal(7), bid=".30", ask=".80")], later
    )

    position = engine.positions["market-1"]
    assert position.exit_order_price == entry - Decimal("0.20")
    assert position.exit_status == "off_track_resting_at_floor"
    assert not engine.closed_trades


def test_the_off_track_exit_can_be_switched_off() -> None:
    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(
        _off_track_exit_settings(paper_probabilistic_off_track_exit_enabled=False)
    )
    engine.cycle([_minimum_no_candidate(now, _WARM_MEMBERS, Decimal(13))], now)
    later = now + timedelta(minutes=5)
    engine.cycle(
        [_minimum_no_candidate(later, _WARM_MEMBERS, Decimal(7), bid=".78", ask=".80")], later
    )
    assert engine.account(later).open_positions == 1


def test_an_off_track_forecast_only_threatens_outcomes_the_miss_can_hurt() -> None:
    """A day running colder than forecast can only help 'X or higher' No and
    'X or below' Yes on a minimum; every other shape may land in its losing
    region, so it leaves."""

    now = datetime(2026, 8, 7, 4, tzinfo=UTC)
    engine = PaperTradingEngine(_off_track_exit_settings())
    base = _minimum_no_candidate(now, _WARM_MEMBERS, Decimal(7))

    def shape(lower: int | None, upper: int | None, outcome: str) -> PaperCandidate:
        return replace(
            base,
            outcome=outcome,
            represented=QuestionTemperatureRange(
                lower=None if lower is None else Decimal(lower),
                upper=None if upper is None else Decimal(upper),
                unit="C",
                kind="minimum",
            ),
        )

    assert engine._off_track_threatens_position(shape(None, 5, "No"))  # Warsaw
    assert engine._off_track_threatens_position(shape(4, 5, "No"))
    assert engine._off_track_threatens_position(shape(4, 5, "Yes"))
    assert not engine._off_track_threatens_position(shape(None, 5, "Yes"))
    assert not engine._off_track_threatens_position(shape(15, None, "No"))
    # A forecast still tracking the day threatens nothing.
    tracking = replace(shape(None, 5, "No"), extrema=replace(base.extrema, minimum_celsius=Decimal(13)))
    tracking = replace(tracking, primary_extrema=tracking.extrema)
    assert not engine._off_track_threatens_position(tracking)


def test_the_forecast_lane_no_longer_buys_yes_on_an_exact_bucket() -> None:
    """Madrid 2026-11-24: 'highest exactly 8C' Yes at 0.89, peak 77 minutes
    behind it, then a late warm front printed 9C. Exact-bucket Yes wins
    cents and loses the stake; the lane skips it unless re-enabled."""

    now = datetime(2026, 8, 7, 15, tzinfo=UTC)  # 17:00 in Paris
    candidate = _forecast_yes_candidate(now, ".88", ".89", observed_maximum=24)
    candidate = replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(24), upper=Decimal(24), unit="C", kind="maximum"
        ),
        forecast=replace(candidate.forecast, member_maxima_celsius=(Decimal(24),) * 182),
    )
    blocked = PaperTradingEngine(_forecast_exit_settings())
    blocked.cycle([candidate], now)
    assert "exact_bucket_yes_disabled" in blocked.signals[-1].reasons
    assert blocked.account(now).open_positions == 0
    assert blocked.account(now).open_orders == 0

    allowed = PaperTradingEngine(
        _forecast_exit_settings(paper_probabilistic_exact_bucket_yes_enabled=True)
    )
    allowed.cycle([candidate], now)
    assert "exact_bucket_yes_disabled" not in allowed.signals[-1].reasons


def test_reversal_before_the_afternoon_does_not_count_as_the_extreme_passing() -> None:
    """Seattle 2026-09-13: 55F overnight, 54F from dawn on, bought 'No 64-65F'
    at 10:09 local because the reading sat 1F under the running maximum for
    hours -- a morning plateau, with the afternoon peak still to come."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_extreme_reversal_enabled=True,
        paper_forecast_min_local_hour_maximum=10,
        paper_probabilistic_exact_bucket_yes_enabled=True,
    )
    # 08:09Z = 10:09 in Europe/Paris; reading 21C for 40 minutes under a 22C max.
    morning = datetime(2026, 8, 7, 7, 29, tzinfo=UTC)
    engine = PaperTradingEngine(settings)
    engine.cycle([_exact_bucket_yes_candidate(morning, Decimal(21))], morning)
    later = morning + timedelta(minutes=40)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons
    assert engine.account(later).open_positions == 0

    # The same 40-minute retreat after 14:00 local is the real thing.
    afternoon = datetime(2026, 8, 7, 12, 30, tzinfo=UTC)  # 14:30 local
    engine.cycle([_exact_bucket_yes_candidate(afternoon, Decimal(21))], afternoon)
    later = afternoon + timedelta(minutes=40)
    engine.cycle([_exact_bucket_yes_candidate(later, Decimal(21))], later)
    assert "extreme_not_yet_passed" not in engine.signals[-1].reasons
    assert engine.account(later).open_positions == 1


def test_no_bet_needs_the_forecast_centre_two_degrees_clear_of_the_bin() -> None:
    """Atlanta 84-85F (ensemble ~86), Chicago 86-87F (ensemble ~88), Munich
    exactly-22 (ensemble 22): every forecast-lane loss was a No on a bin the
    ensemble itself sat on or right next to. The median member extreme must
    clear the nearest bin edge by 2 degrees (market unit)."""

    now = datetime(2026, 8, 7, 16, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_probabilistic_entry_enabled=True,
    )
    calm = tuple((date(2026, 8, 6) - timedelta(days=i), Decimal(29), Decimal(26)) for i in range(7))

    # Threshold "33C or higher" No with the centre at 31.3: 1.7 away -> held.
    close = _threshold_no_candidate(now, calm)
    close = replace(close, forecast=replace(close.forecast, member_maxima_celsius=(Decimal("31.3"),) * 182))
    engine = PaperTradingEngine(settings)
    engine.cycle([close], now)
    assert "forecast_center_too_close_to_bin" in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 0

    # Centre at 30.6: 2.4 away -> fine.
    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, calm)], now)
    assert "forecast_center_too_close_to_bin" not in engine.signals[-1].reasons

    # Exact bucket "exactly 22C" No with the centre ON 22 -> held.
    on_bin = replace(
        _exact_bucket_yes_candidate(now, Decimal(19)), token_id="no", outcome="No"
    )
    engine = PaperTradingEngine(settings)
    engine.cycle([on_bin], now)
    assert "forecast_center_too_close_to_bin" in engine.signals[-1].reasons

    # The same exact bucket as a Yes is not judged by this gate.
    engine = PaperTradingEngine(settings)
    engine.cycle([_exact_bucket_yes_candidate(now, Decimal(19))], now)
    assert "forecast_center_too_close_to_bin" not in engine.signals[-1].reasons


def test_forecast_only_entry_must_clear_the_lanes_own_edge() -> None:
    """2026-11-23 review: at p >= 0.94 the general gate (0.5-2.5c) admitted a
    forecast-only entry, so paper_probabilistic_entry_min_net_edge never
    bound -- a 99.7% forecast bought at 0.975 for ~1.8c against the stake."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)

    def signal_at(ask: str):
        candidate = _candidate(now, str(Decimal(ask) - Decimal("0.02")), ask,
                               bid_size="20", ask_size="20")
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
            primary_extrema=replace(
                candidate.extrema,
                maximum_celsius=Decimal(23),
                latest_received_at=now,
                latest_observed_at=now - timedelta(minutes=58),
            ),
            forecast=EnsembleExtremeForecast(
                station_id="LFPB",
                local_date=date(2026, 8, 7),
                generated_at=now,
                member_maxima_celsius=(Decimal(24),) * 182,
                member_minima_celsius=(Decimal(15),) * 182,
                model_count=4,
                bias_celsius=Decimal("0.2"),
            ),
        )
        engine = PaperTradingEngine(
            Settings(
                execution_mode="paper",
                paper_first_mover_primary_confirmation_seconds=0,
                paper_require_monotonic_confirmation=False,
                paper_require_rapid_exit_book=True,
                paper_probabilistic_entry_enabled=True,
                paper_probabilistic_entry_min_probability=Decimal("0.95"),
                paper_probabilistic_entry_min_net_edge=Decimal("0.02"),
                paper_probabilistic_entry_max_order_notional=Decimal(10),
            )
        )
        engine.cycle([candidate], now)
        return engine.signals[-1]

    thin = signal_at(".975")
    assert thin.model_probability > Decimal("0.99")
    assert thin.net_edge < Decimal("0.02")
    assert thin.allowed is False
    assert "probabilistic_net_edge_below_threshold" in thin.reasons

    wide = signal_at(".95")
    assert wide.net_edge >= Decimal("0.02")
    assert wide.allowed is True


def test_a_forecast_order_fills_on_the_lanes_own_bar() -> None:
    """2026-11-23 review: the taker sweep re-applied the general 0.94 floor,
    so a forecast order the lane approved at 82% was posted, never filled,
    and held its capital until TTL."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".67", ".70", bid_size="20", ask_size="20")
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
        primary_extrema=replace(
            candidate.extrema,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(24),) * 150 + (Decimal(26),) * 32,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_rapid_exit_book=True,
            paper_probabilistic_entry_enabled=True,
            paper_probabilistic_entry_max_order_notional=Decimal(10),
        )
    )

    engine.cycle([candidate], now)
    assert engine.signals[-1].allowed is True
    for seconds in (1, 2, 3):
        later = now + timedelta(seconds=seconds)
        engine.cycle([candidate], later)

    assert engine.account(now + timedelta(seconds=3)).open_positions == 1


def test_a_no_bet_without_recent_history_is_blocked_not_waved_through() -> None:
    """2026-11-23 review: with the history missing (right after a restart) the
    veto passed every No; it now fails closed, tolerating one missing day."""

    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_require_rapid_exit_book=True,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_entry_min_interval_seconds=0,
        paper_probabilistic_recent_history_days=7,
    )
    now = datetime(2026, 8, 7, 16, tzinfo=UTC)
    calm = tuple(
        (date(2026, 8, 6) - timedelta(days=i), Decimal(31), Decimal(26)) for i in range(7)
    )

    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, ())], now)
    assert engine.account(now).open_positions == 0
    assert "recent_history_unavailable" in engine.signals[-1].reasons

    engine = PaperTradingEngine(settings)
    engine.cycle([_threshold_no_candidate(now, calm[:6])], now)  # one day missing
    assert "recent_history_unavailable" not in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 1
