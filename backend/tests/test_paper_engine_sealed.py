from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from paper_engine_helpers import (
    _candidate,
    _exact_bucket_yes_candidate,
    _hold_to_resolution_settings,
    _one_sided_candidate,
    _open_entry_order,
    _verified_contract,
    _wide_book_probabilistic_candidate,
)

from weather_trader.config import Settings
from weather_trader.paper import (
    PaperPosition,
    PaperTradingEngine,
)


def test_contractual_seal_cannot_be_waived_by_forecast_or_secondary_feeds() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper", paper_require_contractual_seal=True,
        paper_first_mover_primary_confirmation_seconds=0,
        paper_first_mover_secondary_enabled=True, paper_first_mover_enabled=True,
        paper_probabilistic_entry_enabled=True,
    )
    engine = PaperTradingEngine(settings)
    verified = _verified_contract(_candidate(now, ".94", ".95"))
    assert engine._signal(verified, now).allowed
    secondary = tuple(
        replace(verified.extrema, latest_source=source)
        for source in ("noaa_aviation_weather", "checkwx_metar")
    )
    for unsafe in (
        _verified_contract(_wide_book_probabilistic_candidate(now)),
        _candidate(now, ".94", ".95"),
        replace(verified, primary_extrema=None, secondary_extrema=secondary),
        replace(verified, primary_extrema=replace(verified.extrema, maximum_celsius=Decimal(22)),
                secondary_extrema=secondary),
        replace(verified, primary_extrema=replace(verified.extrema, latest_received_at=now - timedelta(hours=1))),
        replace(verified, spec=verified.spec.model_copy(update={"resolution_basis_conflict": True})),
        replace(verified, spec=verified.spec.model_copy(update={"unit": "F"})),
    ):
        signal = engine._signal(unsafe, now)
        assert not signal.allowed
        assert "contractual_seal_required" in signal.reasons


@pytest.mark.parametrize("flash", [True, False])
def test_contractual_seal_rechecked_before_pending_entry_fills(flash: bool) -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    for intact in (True, False):
        engine = PaperTradingEngine(Settings(
            execution_mode="paper", paper_require_contractual_seal=True,
            paper_taker_simulation_latency_ms=250,
            paper_monotonic_flash_entry=flash,
            paper_first_mover_primary_confirmation_seconds=0,
        ))
        engine.cycle([_verified_contract(_candidate(now, ".94", ".95", ask_size="50"))], now)
        assert engine.account(now).open_orders == 1
        assert engine.account(now).open_positions == 0
        later = now + timedelta(milliseconds=250)
        assert next(iter(engine.orders.values())).aggressive_after == later
        candidate = _verified_contract(_candidate(later, ".94", ".95", ask_size="50"))
        if not intact:
            candidate = replace(candidate, primary_extrema=None)
        engine.cycle([candidate], later, evaluate_entries=False)
        assert engine.account(later).open_positions == int(intact)
        if not intact:
            assert next(iter(engine.orders.values())).cancel_reason == "contractual_seal_required"
            assert engine.account(later).reserved_for_orders == 0


def test_rapid_exit_book_rejects_oversized_queue_but_enters_sealed_thin_queue() -> None:
    now = datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
    slow = _candidate(now, ".95", ".96", bid_size="100", ask_size="1200")
    slow.book.asks[Decimal("0.99")] = Decimal(1200)
    fast = _candidate(now, ".39", ".40", bid_size="100", ask_size="50")
    fast.book.asks[Decimal("0.99")] = Decimal(50)
    settings = Settings(
        execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=True,
        paper_monotonic_correction_buffer=Decimal(0),
        paper_monotonic_flash_entry=True,
        paper_require_rapid_exit_book=True,
        paper_rapid_exit_max_visible_queue_shares=Decimal(1000),
        paper_first_mover_enabled=False,
    )

    # A queue above the structural cap is still refused outright: too many
    # shares sit ahead of us at 0.99 for the exit to be quick.
    slow_engine = PaperTradingEngine(settings)
    slow_engine.cycle([slow], now)

    assert slow_engine.account(now).open_positions == 0
    assert "rapid_exit_book_not_ready" in slow_engine.signals[-1].reasons

    # A thin queue with no observed buy flow is no longer a veto once the
    # outcome is monotonically sealed. Demand at 0.99 forms *after* the report
    # is priced in, so requiring it beforehand rejects every correct entry.
    fast_engine = PaperTradingEngine(settings)
    fast_engine.cycle([fast], now)

    signal = fast_engine.signals[-1]
    assert signal.recent_buy_flow_shares == 0
    assert "thin_exit_queue_without_real_buy_flow" not in signal.reasons
    assert fast_engine.account(now).open_positions == 1


def test_contractual_source_disagreement_blocks_false_monotonic_certainty() -> None:
    now = datetime(2026, 8, 20, 2, 16, tzinfo=UTC)
    candidate = _candidate(now, ".87", ".88", bid_size="100", ask_size="100")
    candidate = replace(
        candidate,
        # METAR crossed above the represented 23-or-below range, while the
        # contractual Daily Observations table did not.
        extrema=replace(candidate.extrema, maximum_celsius=Decimal(25)),
        primary_extrema=replace(candidate.extrema, maximum_celsius=Decimal(23)),
    )
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0,
            paper_require_primary_source_confirmation=True,
            paper_primary_source_max_disagreement_celsius=Decimal(0),
            paper_quarantined_station_ids="",
        )
    )

    engine.cycle([candidate], now)

    assert engine.account(now).open_positions == 0
    signal = engine.signals[-1]
    assert signal.allowed is False
    assert "primary_secondary_temperature_disagreement" in signal.reasons
    assert "station_disagreement" in signal.reasons
    assert signal.model_probability != Decimal("0.999")
    assert engine.signals[-1].recent_buy_flow_shares == 0


def test_hold_to_resolution_lets_a_sealed_cheap_entry_through_a_thin_book() -> None:
    """A sealed fact at 0.88 with a wide book is only an exit-speed risk: it is
    held to resolution, so the rapid-exit gate must not veto it."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    # Observed max 25 already clears "23C or below", so "No" is a sealed fact.
    candidate = _candidate(now, ".55", ".88", bid_size="8", ask_size="8")
    engine = PaperTradingEngine(_hold_to_resolution_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.allowed is True
    assert signal.hold_to_resolution_entry is True
    assert signal.first_mover_tier == "contractual"
    assert "rapid_exit_book_not_ready" not in signal.reasons
    assert "fast_exit_path_not_ready" not in signal.reasons
    # Small size a thin book can absorb.
    assert engine.account(now).open_orders == 1
    assert engine.account(now).reserved_for_orders <= Decimal("25")


def test_hold_to_resolution_still_needs_a_real_margin() -> None:
    """At 0.96 the round trip barely profits after fees, so the lane must not
    open -- the normal rapid-exit gate still applies."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".55", ".96", bid_size="8", ask_size="8")
    engine = PaperTradingEngine(_hold_to_resolution_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.hold_to_resolution_entry is False
    assert signal.allowed is False
    # The lane declined on margin, so a book-speed gate refuses it -- shown as
    # the single binding reason now, not buried under the rapid-exit breakdown.
    assert "fast_exit_path_not_ready" in signal.reasons


def test_hold_to_resolution_never_opens_without_a_sealed_extreme() -> None:
    """An unsealed market is exactly what the exit gate protects against, so a
    cheap ask alone must not open the lane."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".55", ".88", bid_size="8", ask_size="8")
    # Pull every extreme below the 23C threshold: "23C or below" is undecided.
    unsealed = replace(candidate.extrema, maximum_celsius=Decimal(22))
    candidate = replace(
        candidate,
        extrema=unsealed,
        primary_extrema=unsealed,
        secondary_extrema=(),
    )
    engine = PaperTradingEngine(_hold_to_resolution_settings())

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.hold_to_resolution_entry is False
    assert signal.allowed is False
    assert "monotonic_confirmation_required" in signal.reasons


def test_hold_to_resolution_can_be_disabled() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    candidate = _candidate(now, ".55", ".88", bid_size="8", ask_size="8")
    engine = PaperTradingEngine(
        _hold_to_resolution_settings(paper_hold_to_resolution_enabled=False)
    )

    engine.cycle([candidate], now)

    signal = engine.signals[-1]
    assert signal.hold_to_resolution_entry is False
    assert signal.allowed is False
    # With the lane off, a book-speed gate refuses the sealed cheap entry; that
    # is the reason surfaced now (rapid-exit reasons only show when they are the
    # sole blocker -- 2026-09-10 cleanup).
    assert "fast_exit_path_not_ready" in signal.reasons


def test_sealed_market_without_an_ask_posts_a_bid_instead_of_refusing() -> None:
    """`reference_price` used to fall back to $1.00 when nobody was offering.

    That makes net edge, expected value and round-trip profit negative by
    construction, so a physically sealed outcome was rejected before anyone
    asked what price we would have been happy to bid.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.96")], now)

    signal = engine.signals[-1]
    assert signal.sealed_maker_entry is True
    # The waiver has to reach `allowed`, not just the reasons list.
    assert signal.allowed is True
    assert signal.reasons == ()
    # Priced at the bid we would post, not at the $1.00 nobody is offering.
    assert signal.ask_price == Decimal("0.97")
    order = _open_entry_order(engine)
    assert order.limit_price == Decimal("0.97")


def test_sealed_maker_uses_the_fast_release_clock_too() -> None:
    """2026-09-11, explicit user request after measuring it: sealed_maker

    rests at the same 0.07%-fill-rate shape as first_mover (3 of 4,272
    historical orders), so it now shares the same short TTL and immediate
    aggressive-check instead of tying up cash for the general 300s/5s.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.96")], now)

    signal = engine.signals[-1]
    assert signal.sealed_maker_entry is True
    order = _open_entry_order(engine)
    assert order.expires_at == now + timedelta(
        seconds=engine._settings.paper_first_mover_order_ttl_seconds
    )
    assert order.aggressive_after == now + timedelta(
        seconds=engine._settings.paper_first_mover_aggressive_after_seconds
    )


def test_a_sealed_outcome_takes_a_099_ask_instead_of_resting_a_doomed_bid() -> None:
    """A physically sealed outcome whose only offer is at 0.99 used to rest a
    maker bid one tick below it and expire unfilled (nobody sells a sealed
    winner cheap). Settlement at 1.00 has no exit fee, so taking the 0.99 ask
    and holding still clears a small positive edge -- and it actually fills.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

    signal = engine.signals[-1]
    assert signal.sealed_maker_entry is True
    assert signal.allowed is True
    (order,) = [o for o in engine.orders.values() if o.purpose == "ENTRY"]
    # Takes the visible 0.99 ask, not a 0.98 maker bid.
    assert order.limit_price == Decimal("0.99")
    # The one immediate-entry path allowed to price above paper_max_entry_price.
    assert order.max_entry_price == Decimal("0.99")
    # Aggressive from the first tick -- a taker, not a resting bid.
    assert order.aggressive_after == now
    # And it actually crosses: a position opens in the same cycle rather than
    # a bid sitting until maker_ttl_expired.
    assert engine.account(now).open_positions == 1


def test_the_sealed_settlement_taker_can_be_switched_off() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            paper_sealed_settlement_taker_enabled=False,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

    # Falls back to the resting maker bid below the ask.
    assert _open_entry_order(engine).limit_price == Decimal("0.98")


def test_the_sealed_settlement_taker_is_not_flipped_back_at_099() -> None:
    """The whole point of paying up to ~0.99 for an already-sealed outcome is
    to hold it for the 1.00 settlement (~+0.0095/share, no exit fee) instead
    of the usual ~0.99 flip. `_arm_exit_orders` used to post a competing GTC
    sell for every position regardless of lane, so the first buyer at
    entry + $0.001 (well under the true 1.00 payout) would take it and this
    lane's entire economic reason for reaching above paper_max_entry_price
    was thrown away. 2026-09-20, user-reported: "las apuestas que mete en 99
    las cierra en 99, las tiene que cerrar en 100"."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

    assert engine.account(now).open_positions == 1
    position = engine.positions["market-1"]
    assert position.sealed_settlement_entry is True
    assert position.exit_order_submitted_at is None


def test_any_near_par_entry_holds_for_settlement_not_just_the_taker_lane() -> None:
    """2026-09-21, user-reported (Tel Aviv): a plain two_source entry at
    0.983 -- not the sealed-settlement taker, just an ordinary fast/monotonic
    fill that happened to land close to par -- sold at 0.99 six seconds
    later for +$0.001. `_holds_for_settlement` generalizes the taker lane's
    fix to any position whose own entry price already sits at or above
    paper_fast_entry_floor, regardless of which lane produced it."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(Settings(execution_mode="paper"))
    position = PaperPosition(
        position_id="p1",
        market_id="market-1",
        token_id="no",
        title="Will the highest temperature in Tel Aviv be 27C or below on September 21?",
        city="Tel Aviv",
        target_date=date(2026, 9, 21),
        outcome="No",
        opened_at=now,
        shares=Decimal("0.16"),
        average_entry=Decimal("0.983"),
        cost_basis=Decimal("0.15728"),
        mark_price=Decimal("0.983"),
        unrealized_pnl=Decimal(0),
    )
    engine.positions[position.market_id] = position
    book = _one_sided_candidate(now, "0.99").book

    engine._arm_exit_orders({"no": book}, now)

    assert engine.positions["market-1"].exit_order_submitted_at is None


def test_the_sealed_settlement_taker_stays_open_even_with_a_099_buyer_present() -> None:
    """`_mark_and_exit` reads `position.exit_order_price` (a bare Pydantic
    default of 0.99) regardless of whether `_arm_exit_orders` ever ran, so
    skipping `_arm_exit_orders` alone is not enough -- `immediate_bid_ready`
    would still fire and liquidate the position the moment a book shows a
    full-depth 0.99 bid. Confirms that path is closed too."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            paper_exit_confirmation_seconds=3,
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)
    position = engine.positions["market-1"]
    assert position.sealed_settlement_entry is True

    later = now + timedelta(seconds=10)
    engine.cycle(
        [_candidate(later, "0.99", "1.00", bid_size="100", ask_size="100")],
        later,
    )

    assert engine.account(later).open_positions == 1
    assert not engine.closed_trades


def test_the_sealed_settlement_taker_needs_the_settlement_round_trip_to_pay() -> None:
    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            # 0.99 -> settlement clears only ~0.0095; demand more than that.
            paper_sealed_settlement_min_net_edge=Decimal("0.02"),
        )
    )

    engine.cycle([_candidate(now, "0.98", "0.99", ask_size="40")], now)

    assert _open_entry_order(engine).limit_price == Decimal("0.98")


def test_sealed_maker_bid_still_stops_at_the_round_trip_ceiling() -> None:
    """The round-trip against the 0.99 exit is what caps the bid, and it does.

    The ceiling is computed live (`_sealed_maker_ceiling`), not the flat
    0.985 `paper_max_entry_price` -- so a resting best bid between 0.985
    and true breakeven can still be matched/beaten, which is the point of
    making it dynamic.
    """

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.99")], now)

    signal = engine.signals[-1]
    ceiling = engine._sealed_maker_ceiling(
        signal.model_probability, engine._min_edge_for(signal.model_probability)
    )
    assert ceiling > Decimal("0.985")  # dynamic ceiling floats above the old flat cap
    resting = [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status in {"OPEN", "PARTIAL"}
    ]
    assert all(order.limit_price <= ceiling for order in resting)


def test_sealed_maker_lane_can_be_switched_off() -> None:
    """The old refusal stays one setting away."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(
            execution_mode="paper",
            paper_first_mover_primary_confirmation_seconds=0,
            paper_require_rapid_exit_book=True,
            paper_sealed_maker_entry_enabled=False,
        )
    )

    engine.cycle([_one_sided_candidate(now, "0.96")], now)

    assert engine.signals[-1].sealed_maker_entry is False
    assert not [
        order
        for order in engine.orders.values()
        if order.purpose == "ENTRY" and order.status in {"OPEN", "PARTIAL"}
    ]


def test_unsealed_market_without_an_ask_is_still_refused() -> None:
    """The lane opens on a physical seal only, never on a forecast."""

    now = datetime(2026, 8, 7, 20, tzinfo=UTC)
    engine = PaperTradingEngine(
        Settings(execution_mode="paper", paper_first_mover_primary_confirmation_seconds=0)
    )

    candidate = _one_sided_candidate(now, "0.96")
    # 20C leaves the "23C or below" question wide open, so nothing is sealed.
    unsealed = replace(candidate.extrema, maximum_celsius=Decimal(20))
    engine.cycle(
        [replace(candidate, extrema=unsealed, primary_extrema=unsealed)], now
    )

    assert engine.signals[-1].sealed_maker_entry is False


def test_reversal_gate_holds_no_bets_too_and_spares_sealed_entries() -> None:
    """Chicago/Atlanta/Warsaw 2026-09-12 were all No bets placed before the
    extreme formed; the gate is not about the side of the bet. A sealed
    (monotonic) entry rests on a recorded extreme and is never held."""

    now = datetime(2026, 8, 7, 13, 56, tzinfo=UTC)
    settings = Settings(
        execution_mode="paper",
        paper_first_mover_primary_confirmation_seconds=0,
        paper_require_monotonic_confirmation=False,
        paper_probabilistic_entry_enabled=True,
        paper_probabilistic_extreme_reversal_enabled=True,
    )
    no_bet = replace(_exact_bucket_yes_candidate(now, Decimal(22)), token_id="no", outcome="No")
    engine = PaperTradingEngine(settings)
    engine.cycle([no_bet], now)
    assert "extreme_not_yet_passed" in engine.signals[-1].reasons
    assert engine.account(now).open_positions == 0

    # Sealed: the running maximum (25C) already exceeds the "23C or below"
    # bucket in `_candidate`, a physical fact the gate must not second-guess.
    engine = PaperTradingEngine(settings)
    engine.cycle([_candidate(now, ".95", ".97")], now)
    assert "extreme_not_yet_passed" not in engine.signals[-1].reasons
