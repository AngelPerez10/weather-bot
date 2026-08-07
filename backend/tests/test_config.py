import pytest
from pydantic import ValidationError

from snipe_bot.config import Settings


def test_defaults_match_spec():
    s = Settings()
    assert s.sports_watchlist_max == 12
    assert s.sports_external_start_lead_seconds == 0.0
    assert s.bank_usd == 1000.0
    assert s.order_usd == 25.0
    assert s.min_ask == 0.98
    assert s.max_deploy_usd == 400.0
    assert s.min_order_usd == 2.5
    assert s.poll_sec == 0.02
    assert s.market_refresh_sec == 10.0
    assert s.sportradar_schedule_poll_sec == 3600.0
    assert s.kickoff_shadow_enabled is True
    assert s.kickoff_hot_lane_enabled is False
    assert s.kickoff_shadow_poll_sec == 1.5
    assert s.kickoff_shadow_idle_poll_sec == 300.0
    assert s.kickoff_shadow_daily_budget == 80
    assert s.dashboard_token == ""
    assert s.host == "127.0.0.1"
    assert s.api_docs_enabled is False
    assert s.live_execution_enabled is False
    assert s.frontend_dir is None
    assert s.sports_score_fallback_poll_sec == 0.02
    assert s.sports_flashscore_enabled is True
    assert s.sports_flashscore_poll_sec == 0.02
    assert s.sports_flashscore_direct_poll_sec == 0.10
    assert "flashscore.ninja" in s.sports_flashscore_url
    assert s.sports_goal_window_seconds == 90.0
    assert s.sports_goal_confirmation_seconds == 0.0
    assert s.sports_goal_min_ask == 0.70
    assert s.sports_goal_max_ask == 0.97
    assert s.sports_goal_max_order_usd == 25.0
    assert s.sports_order_latency_ms == 0.0
    assert s.sports_goal_ask_hunt_ms == 0.0
    assert s.redeem_poll_sec == 1.0
    assert s.fee_bps == 0.0
    assert s.sports_taker_fee_rate == 0.05
    assert s.sports_manual_only is True
    assert s.sports_soccer_goal_only is True
    assert s.http_connect_timeout_sec == 1.0
    assert s.http_read_timeout_sec == 3.0
    assert s.http_keepalive_connections == 40


def test_database_url_accepts_conventional_environment_name(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.test/bot")

    settings = Settings()

    assert settings.database_url == "postgresql://example.test/bot"


def test_public_bind_requires_strong_dashboard_token():
    with pytest.raises(ValidationError, match="non-loopback"):
        Settings(host="0.0.0.0")

    with pytest.raises(ValidationError, match="at least 32"):
        Settings(host="0.0.0.0", dashboard_token="too-short")

    settings = Settings(host="0.0.0.0", dashboard_token="x" * 32)
    assert settings.host == "0.0.0.0"


def test_live_execution_latch_fails_closed():
    with pytest.raises(ValidationError, match="paper-only"):
        Settings(live_execution_enabled=True)


def test_arb_monitor_defaults():
    s = Settings()
    assert s.arb_monitor_enabled is True
    assert s.arb_taker_fee_rate == 0.03
    assert s.arb_edge_buffer == 0.0025
    assert s.arb_near_miss_slack == 0.01
    assert s.arb_shadow_notional_usd == 25.0
    assert s.arb_scan_every_sec == 2.5
    assert s.arb_mlb_daily_enabled is True
    assert s.arb_mlb_series_id == 3
    assert s.arb_mlb_refresh_sec == 60.0
    assert s.arb_mlb_timezone == "America/New_York"
    assert s.arb_paper_execution_enabled is True
    assert s.arb_paper_order_latency_ms == 150.0
    assert s.arb_paper_max_packages_per_scan == 1


def test_no_crypto_settings_remain():
    assert not any(name.startswith("crypto_") for name in Settings.model_fields)
