from decimal import Decimal

import pytest
from pydantic import ValidationError

from weather_trader.config import Settings


def test_paper_mode_is_available_but_live_mode_does_not_exist() -> None:
    assert Settings(execution_mode="paper").execution_mode == "paper"
    with pytest.raises(ValidationError, match="execution_mode"):
        Settings(execution_mode="live")


def test_paper_cycle_and_weather_tolerance_match_operational_feeds() -> None:
    settings = Settings(execution_mode="paper")

    assert settings.paper_cycle_seconds == 1
    assert settings.paper_book_reconcile_seconds == 3
    assert settings.paper_signal_audit_heartbeat_seconds == 300
    assert settings.paper_weather_max_age_seconds == 3600
    assert settings.paper_forecast_flash_entry is True
    assert settings.paper_forecast_refresh_seconds == 600
    assert "google_weathernext2_ensemble" in settings.open_meteo_ensemble_models
    assert settings.paper_reference_entry_floor == Decimal("0.70")
    assert settings.paper_max_city_notional == Decimal("60")
    assert settings.paper_max_open_markets == 6
    assert settings.paper_market_stream_max_tokens == 400
    assert settings.paper_market_stream_max_connections == 4
    assert settings.paper_anomaly_entry_floor == Decimal("0.50")
    assert settings.paper_anomaly_max_order_notional == Decimal(10)
    assert settings.paper_monotonic_correction_buffer == Decimal("0.5")
    assert settings.paper_max_value_open_markets == 2
    assert settings.paper_max_entry_price == Decimal("0.985")
