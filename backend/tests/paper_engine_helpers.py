"""Builders shared by the paper-engine tests."""

from dataclasses import replace
from datetime import date, datetime, timedelta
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
from weather_trader.market_data import LocalOrderBook
from weather_trader.paper import (
    PaperCandidate,
    PaperOrder,
    PaperTradingEngine,
    StationExtrema,
)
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
    extrema = StationExtrema("LFPB", date(2026, 8, 7), Decimal(25), Decimal(15), now)
    return PaperCandidate(
        market=market,
        spec=spec,
        represented=represented,
        extrema=extrema,
        primary_extrema=extrema,
        token_id="no",
        book=book,
    )


def _verified_contract(candidate: PaperCandidate) -> PaperCandidate:
    return replace(
        candidate,
        spec=candidate.spec.model_copy(update={"ambiguities": ()}),
        market=candidate.market.model_copy(update={"no_trade_reasons": ("market_restricted",)}),
    )


def _strict_price_signal(now, prob_members, *, strict_floor):
    """>98c candidate whose model probability is driven by the ensemble spread."""

    candidate = _candidate(now, ".982", ".99", bid_size="20", ask_size="20")
    hot = Decimal(24)
    members = (hot,) * prob_members + (Decimal(26),) * (182 - prob_members)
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
            member_maxima_celsius=members,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_monotonic_confirmation=False,
            paper_require_fast_exit_liquidity=False,
            paper_forecast_flash_entry=True,
            paper_strict_price_min_probability=strict_floor,
        )
    )
    engine.cycle([candidate], now)
    return engine.signals[-1]


def _hold_to_resolution_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": True,
        "paper_monotonic_correction_buffer": Decimal(0),
        "paper_require_rapid_exit_book": True,
        "paper_require_fast_exit_path": True,
        # Widen the general entry-spread gate so the thin book reaches the
        # book-speed gates the hold lane is meant to waive.
        "paper_max_entry_spread": Decimal("0.50"),
        "paper_fast_exit_max_spread": Decimal("0.02"),
        "paper_quarantined_station_ids": "",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _wide_book_probabilistic_candidate(now, bid=".955", ask=".965"):
    """Forecast-confirmed, unsealed, on a thin overnight book.

    At the default quote the spread is inside the entry gate but the fast-flip
    depth/queue checks fail the way a quiet overnight book does -- what the
    book-speed waiver is for. A wider bid/ask exercises the per-lane spread
    ceiling instead.
    """

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    return replace(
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


def _forecast_yes_candidate(
    now: datetime, bid: str, ask: str, *, observed_maximum: int = 20
) -> PaperCandidate:
    """A forecast (unsealed) position on the "Yes" side of "23C or below".

    Nothing about the reading seals it -- the day's maximum can still climb
    past 23C -- so it can only enter through the probabilistic lane, which is
    exactly the population the weather-driven exit governs.
    """

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    book = LocalOrderBook("yes")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "yes",
            "bids": [{"price": bid, "size": "20"}],
            "asks": [{"price": ask, "size": "20"}],
            "hash": f"yes-{bid}-{ask}",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(observed_maximum),
        latest_received_at=now,
    )
    return replace(
        candidate,
        outcome="Yes",
        token_id="yes",
        book=book,
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(20),) * 182,
            member_minima_celsius=(Decimal(12),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def _forecast_exit_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_max_order_notional": Decimal(10),
        "paper_exit_confirmation_seconds": 3,
        "paper_stop_loss_enabled": True,
        "paper_stop_loss_price": Decimal("0.50"),
        "paper_stop_loss_confirmation_seconds": 10,
        # The 2026-09-06 "exit on the weather, not the price" mode these
        # tests document; production runs the 0.08 drawdown cap since
        # 2026-09-14 (see the test right below).
        "paper_probabilistic_entry_max_drawdown": Decimal(0),
    }
    base.update(overrides)
    return Settings(**base)


def _first_mover_single_source_candidate(
    now: datetime, *, member_maxima: tuple[Decimal, ...] | None
) -> PaperCandidate:
    """The bounded first-mover single_source lane (the Austin KAUS shape): one
    fresh secondary crossing the 23C strike, primary present but not crossing.

    ``member_maxima`` is the ensemble's forecast for the day's high. None means
    no forecast at all. This lane's model_probability is a fixed 0.997, so the
    probability gate never depends on the forecast -- the sanity veto is the
    only thing that can weigh the ensemble here.
    """

    candidate = _candidate(now, ".91", ".92", bid_size="100", ask_size="100")
    secondary = replace(
        candidate.extrema,
        maximum_celsius=Decimal(25),
        latest_observed_at=now - timedelta(seconds=600),
        latest_received_at=now,
        latest_source="noaa_aviation_weather",
    )
    forecast = (
        None
        if member_maxima is None
        else EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=member_maxima,
            member_minima_celsius=(Decimal(10),) * len(member_maxima),
            model_count=4,
            bias_celsius=Decimal("0.2"),
        )
    )
    return replace(
        candidate,
        extrema=secondary,
        secondary_extrema=(secondary,),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
        forecast=forecast,
    )


def _first_mover_single_source_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_primary_source_confirmation": True,
        "paper_require_monotonic_confirmation": True,
        "paper_monotonic_flash_entry": True,
        "paper_require_rapid_exit_book": True,
        "paper_first_mover_secondary_enabled": True,
        "paper_first_mover_single_source_enabled": True,
        "paper_first_mover_max_observation_lag_seconds": 900,
        "paper_first_mover_single_source_max_order_notional": Decimal(5),
        "paper_first_mover_single_source_confirmation_seconds": 0,
        "paper_quarantined_station_ids": "",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


_VETO_REASON = "ensemble_sanity_veto_uncorroborated_reading"


def _other_contract(base: PaperCandidate, market_id: str, slug: str) -> PaperCandidate:
    """Different markets must never share one book or a pair of outcome IDs."""
    tokens = {row.token_id: f"{market_id}-{row.token_id}" for row in base.market.outcomes}
    outcomes = tuple(
        row.model_copy(update={"token_id": tokens[row.token_id]}) for row in base.market.outcomes
    )
    book = base.book.clone()
    book.token_id = tokens[base.token_id]
    return replace(
        base, token_id=book.token_id, book=book,
        market=base.market.model_copy(update={
            "market_id": market_id, "slug": slug, "condition_id": f"condition-{market_id}",
            "outcomes": outcomes,
        }),
        spec=base.spec.model_copy(update={"market_id": market_id}),
    )


def _forecast_candidate(now: datetime, market_id: str, station: str) -> PaperCandidate:
    base = _other_contract(
        _candidate(now, ".95", ".97", bid_size="20", ask_size="20"), market_id, market_id
    )
    return replace(
        base,
        spec=base.spec.model_copy(update={"station_id": station}),
        represented=QuestionTemperatureRange(
            lower=Decimal(26), upper=Decimal(26), unit="C", kind="maximum"
        ),
        extrema=replace(
            base.extrema,
            station_id=station,
            maximum_celsius=Decimal(23),
            latest_received_at=now - timedelta(minutes=58),
        ),
        primary_extrema=replace(
            base.extrema,
            station_id=station,
            maximum_celsius=Decimal(23),
            latest_received_at=now,
            latest_observed_at=now - timedelta(minutes=58),
        ),
        forecast=EnsembleExtremeForecast(
            station_id=station,
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(30),) * 182,
            member_minima_celsius=(Decimal(15),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def _open_entry_order(engine: PaperTradingEngine) -> PaperOrder:
    """The single resting entry order, so a test never guesses its limit."""

    resting = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status in {"OPEN", "PARTIAL"}
    ]
    assert len(resting) == 1
    return resting[0]


def _one_sided_candidate(now: datetime, bid: str, *, bid_size: str = "200") -> PaperCandidate:
    """A sealed market where nobody is offering -- the reference trader's book.

    Buenos Aires 2026-09-04: the 05:00Z METAR put the day's minimum at 7C,
    sealing the "9C" bucket, and the book had no ask at all. The only way in is
    the bid we post.
    """

    candidate = _candidate(now, bid, "0.99")
    book = LocalOrderBook(candidate.token_id)
    book.apply(
        {
            "event_type": "book",
            "asset_id": candidate.token_id,
            "bids": [{"price": bid, "size": bid_size}],
            "asks": [],
            "hash": f"{bid}-none",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    return replace(candidate, book=book)


def _forecast_yes_band_candidate(
    now: datetime,
    bid: str,
    ask: str,
    *,
    running_minimum: int = 25,
    latest_temperature: int = 25,
    forecast: EnsembleExtremeForecast | None = "default",  # type: ignore[assignment]
) -> PaperCandidate:
    """A forecast (unsealed) "Yes" position on a two-sided band: "lowest
    between 25-26C". A band can never earn monotonic certainty --
    `yes_is_monotonically_certain` structurally requires the *other* bound to
    be None -- so it can only enter through the probabilistic lane, exactly
    the population `_band_reading_locked_by_reversal` governs.
    """

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    book = LocalOrderBook("yes")
    book.apply(
        {
            "event_type": "book",
            "asset_id": "yes",
            "bids": [{"price": bid, "size": "20"}],
            "asks": [{"price": ask, "size": "20"}],
            "hash": f"yes-{bid}-{ask}",
            "timestamp": int(now.timestamp() * 1000),
        }
    )
    represented = QuestionTemperatureRange(Decimal(25), Decimal(26), "C", "minimum")
    extrema = replace(
        candidate.extrema,
        minimum_celsius=Decimal(running_minimum),
        latest_temperature_celsius=Decimal(latest_temperature),
        latest_received_at=now,
    )
    resolved_forecast = (
        EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(20),) * 182,
            member_minima_celsius=(Decimal(25),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        )
        if forecast == "default"
        else forecast
    )
    return replace(
        candidate,
        outcome="Yes",
        token_id="yes",
        book=book,
        represented=represented,
        extrema=extrema,
        primary_extrema=extrema,
        forecast=resolved_forecast,
    )


def _bare_order(
    *,
    order_id: str,
    submitted_at: datetime,
    reference_score: Decimal,
    first_mover_tier: str = "none",
    status: str = "OPEN",
    limit_price: Decimal = Decimal("0.90"),
) -> PaperOrder:
    """A minimal resting ENTRY order, for testing `_preempt_for_better_signal`

    in isolation without needing a full candidate/book/signal fixture.
    """

    return PaperOrder(
        order_id=order_id,
        signal_id=f"signal-{order_id}",
        market_id=f"market-{order_id}",
        token_id=f"token-{order_id}",
        title="test market",
        city="Testville",
        target_date=submitted_at.date(),
        outcome="No",
        side="BUY",
        purpose="ENTRY",
        limit_price=limit_price,
        original_shares=Decimal(10),
        remaining_shares=Decimal(10),
        queue_ahead_shares=Decimal(0),
        submitted_at=submitted_at,
        expires_at=submitted_at + timedelta(seconds=300),
        status=status,  # type: ignore[arg-type]
        first_mover_tier=first_mover_tier,  # type: ignore[arg-type]
        reference_score=reference_score,
    )


def _exact_bucket_yes_candidate(now: datetime, latest_celsius: Decimal) -> PaperCandidate:
    """Munich 2026-09-12 shape: 'highest exactly 22C' Yes at 15:56 local with
    the station reading on the number, 94.8% of the ensemble agreeing."""

    candidate = _candidate(now, ".78", ".79", bid_size="20", ask_size="20")
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(22),
        minimum_celsius=Decimal(13),
        latest_temperature_celsius=latest_celsius,
        latest_received_at=now,
        latest_observed_at=now - timedelta(minutes=5),
    )
    return replace(
        candidate,
        token_id="yes",
        outcome="Yes",
        represented=QuestionTemperatureRange(
            lower=Decimal(22), upper=Decimal(22), unit="C", kind="maximum"
        ),
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(22),) * 173 + (Decimal(23),) * 9,
            member_minima_celsius=(Decimal(13),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def _threshold_no_candidate(
    now: datetime, recent: tuple[tuple[date, Decimal, Decimal], ...]
) -> PaperCandidate:
    """Panama 2026-09-12 shape: 'highest 33C or higher' No on a 98% ensemble,
    bought at 0.86 with the station at 31C mid-morning."""

    candidate = _candidate(now, ".85", ".86", bid_size="20", ask_size="20")
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(31),
        minimum_celsius=Decimal(26),
        latest_temperature_celsius=Decimal(31),
        latest_received_at=now,
        latest_observed_at=now - timedelta(minutes=5),
    )
    return replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=Decimal(33), upper=None, unit="C", kind="maximum"
        ),
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal("30.6"),) * 178 + (Decimal(33),) * 4,
            member_minima_celsius=(Decimal(26),) * 182,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
        recent_daily_extremes=recent,
    )


def replace_settings(settings: Settings, **overrides: object) -> Settings:
    return settings.model_copy(update=overrides)


def _minimum_no_candidate(
    now: datetime,
    members_min: tuple[Decimal, ...],
    observed_min: Decimal,
    *,
    bid: str = ".85",
    ask: str = ".86",
) -> PaperCandidate:
    """Warsaw 2026-09-13 shape: 'lowest 5C or below' No on a 99.7% ensemble."""

    candidate = _candidate(now, bid, ask, bid_size="20", ask_size="20")
    extrema = replace(
        candidate.extrema,
        maximum_celsius=Decimal(19),
        minimum_celsius=observed_min,
        latest_temperature_celsius=observed_min + Decimal(2),
        latest_received_at=now,
        latest_observed_at=now - timedelta(minutes=5),
    )
    return replace(
        candidate,
        represented=QuestionTemperatureRange(
            lower=None, upper=Decimal(5), unit="C", kind="minimum"
        ),
        extrema=extrema,
        primary_extrema=extrema,
        forecast=EnsembleExtremeForecast(
            station_id="LFPB",
            local_date=date(2026, 8, 7),
            generated_at=now,
            member_maxima_celsius=(Decimal(19),) * len(members_min),
            member_minima_celsius=members_min,
            model_count=4,
            bias_celsius=Decimal("0.2"),
        ),
    )


def _off_track_exit_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "execution_mode": "paper",
        "paper_first_mover_primary_confirmation_seconds": 0,
        "paper_require_monotonic_confirmation": False,
        "paper_require_rapid_exit_book": True,
        "paper_probabilistic_entry_enabled": True,
        "paper_probabilistic_entry_min_interval_seconds": 0,
    }
    base.update(overrides)
    return Settings(**base)


_WARM_MEMBERS = (Decimal(11),) * 90 + (Decimal(12),) * 60 + (Decimal(13),) * 32
