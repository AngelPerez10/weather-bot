from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from weather_trader.domain.models import TemperatureDistribution


def test_temperature_distribution_rejects_invalid_probability_mass() -> None:
    with pytest.raises(ValidationError, match="sum to one"):
        TemperatureDistribution(
            generated_at=datetime.now(UTC),
            station_id="KJFK",
            probabilities={31: Decimal("0.4"), 32: Decimal("0.4")},
            probability_no_further_increase=Decimal("0.4"),
            probability_increase_1_or_more=Decimal("0.4"),
            probability_increase_2_or_more=Decimal(0),
            model_version="test",
            data_freshness_seconds=0,
            confidence=Decimal("0.5"),
        )
