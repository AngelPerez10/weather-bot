from decimal import Decimal

from weather_trader.signals.intraday_model import IntradayMaximumNoModel
from weather_trader.signals.temperature_market import QuestionTemperatureRange


def test_late_day_model_prefers_no_for_unlikely_higher_exact_bucket() -> None:
    represented = QuestionTemperatureRange(
        lower=Decimal(27), upper=Decimal(27), unit="C", kind="maximum"
    )

    probability = IntradayMaximumNoModel().probability_no(
        represented=represented,
        observed_maximum_celsius=Decimal(25),
        local_hour=20,
    )

    assert probability == Decimal("0.97")


def test_intraday_model_does_not_predict_daily_minimums() -> None:
    represented = QuestionTemperatureRange(
        lower=Decimal(12), upper=Decimal(12), unit="C", kind="minimum"
    )

    probability = IntradayMaximumNoModel().probability_no(
        represented=represented,
        observed_maximum_celsius=Decimal(25),
        local_hour=20,
    )

    assert probability == Decimal("0.50")
