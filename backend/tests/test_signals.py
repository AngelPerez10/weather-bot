from decimal import Decimal

from weather_trader.signals import (
    EntrySignalGate,
    SignalInput,
    TemperatureOutcomeParser,
)


def test_temperature_outcome_parser_requires_matching_units() -> None:
    parser = TemperatureOutcomeParser()
    assert parser.parse("31–32°C", "C").contains(Decimal("31.5"))
    assert not parser.parse("31–32°C", "C").contains(Decimal("32.1"))


def test_signal_gate_requires_all_safety_conditions() -> None:
    input = SignalInput(
        model_probability=Decimal("0.97"),
        ask_price=Decimal("0.90"),
        fees=Decimal("0.002"),
        expected_slippage=Decimal("0.001"),
        adverse_selection_penalty=Decimal("0.001"),
        data_uncertainty_penalty=Decimal("0.001"),
        weather_data_age_seconds=30,
        resolution_confidence=Decimal(1),
        exit_liquidity_satisfied=True,
        maximum_spread_satisfied=True,
        daily_loss_limit_reached=False,
        market_loss_limit_reached=False,
        station_disagreement=False,
        rules_unchanged=True,
        orderbook_synchronized=True,
    )
    assert EntrySignalGate().evaluate(input).allowed is True
    rejected = EntrySignalGate().evaluate(
        input.__class__(**{**input.__dict__, "station_disagreement": True})
    )
    assert rejected.allowed is False
    assert "station_disagreement" in rejected.reasons
