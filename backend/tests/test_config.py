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
    assert settings.paper_book_reconcile_seconds == 30
    assert settings.paper_signal_audit_heartbeat_seconds == 300
    assert settings.paper_weather_max_age_seconds == 3600
    assert settings.paper_forecast_flash_entry is True
    assert settings.paper_forecast_refresh_seconds == 600
    assert settings.paper_forecast_batch_size == 5
    assert settings.paper_forecast_max_concurrency == 4
    assert settings.open_meteo_daily_weighted_call_budget == 140_000
    assert "google_weathernext2_ensemble" in settings.open_meteo_ensemble_models
    assert settings.paper_reference_entry_floor == Decimal("0.001")
    assert settings.paper_ensemble_entry_floor == Decimal("0.001")
    assert settings.paper_monotonic_entry_floor == Decimal("0.001")
    assert settings.paper_max_city_notional == Decimal("200")
    assert settings.paper_max_open_markets == 0
    assert settings.paper_deploy_limit == Decimal("750")
    assert settings.paper_reserve == 0
    assert settings.paper_shadow_live_enabled is True
    assert settings.paper_market_stream_max_tokens == 400
    # 400 x 8 = 3,200 tokens, comfortably above the ~2,112 candidate universe
    # measured live. A market with no book reads as ask=1.00 and rejects as a
    # wide spread rather than as missing data, so an undersized budget is not
    # visible in the rejection counters.
    assert settings.paper_market_stream_max_connections == 8
    assert (
        settings.paper_market_stream_max_tokens
        * settings.paper_market_stream_max_connections
        >= 2_800
    )
    assert settings.paper_market_reactor_coalesce_ms == 50
    assert settings.paper_persistence_coalesce_ms == 500
    assert settings.paper_anomaly_entry_floor == Decimal("0.001")
    assert settings.paper_monotonic_correction_buffer == Decimal("0.5")
    assert settings.paper_daily_entry_limit == 0
    assert settings.paper_daily_value_entry_limit == 0
    assert settings.paper_max_value_open_markets == 0
    # 0 means "no cap" for this lane, so the most speculative band stays bounded
    # by both a market count and its own per-order notional ceiling.
    assert settings.paper_max_anomaly_open_markets == 1
    assert settings.paper_anomaly_max_order_notional == Decimal(10)
    # Every winning trade on record entered at 0.985 or below; above 0.9889 the
    # 0.99 exit's round-trip fee turns net-negative even on a correct call.
    assert settings.paper_max_entry_price == Decimal("0.985")
    assert settings.checkwx_daily_request_budget == 3_000
    assert settings.twc_enabled is False
    assert settings.twc_daily_request_budget == 50_000
    assert settings.twc_refresh_seconds == 5
    # tgftp costs one request per station, so the fast lane trades granularity
    # for covering every station rather than a quarter of them; the 3s hot lane
    # still carries the highest-priority stations.
    assert settings.paper_fast_weather_refresh_seconds == 15
    assert settings.tgftp_station_count == 48
    assert settings.paper_fast_weather_station_count == 25
    assert settings.paper_first_mover_enabled is True
    assert settings.paper_hot_weather_refresh_seconds == 2
    assert settings.paper_hot_weather_station_count == 20
    assert settings.paper_actionable_station_promotion_seconds == 180
    assert settings.paper_require_passive_burst is False
    assert settings.paper_passive_burst_min_samples == 20
    assert settings.paper_passive_burst_max_contexts_per_token == 8
    assert settings.paper_passive_burst_checkpoint_seconds == 30
    assert settings.paper_passive_burst_min_feature_count == 2
    assert settings.paper_passive_burst_min_probability_5s == Decimal("0.50")
    assert settings.paper_passive_burst_min_probability_15s == Decimal("0.70")
    assert settings.twc_priority_station_count == 5
    assert settings.paper_first_mover_secondary_enabled is False
    assert settings.paper_first_mover_single_source_enabled is False
    # None: the single-source lane rides the general per-order cap and grows
    # with realized profit. Its loss case needs a data error, not an unlucky
    # outcome, and 1,668 combined reference and paper trades have produced no
    # full-notional loss.
    assert settings.paper_first_mover_single_source_max_order_notional is None
