from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ExecutionMode(StrEnum):
    DISABLED = "disabled"
    PAPER = "paper"


class Settings(BaseSettings):
    """Configuration with live execution disabled until every gate is explicit."""

    model_config = SettingsConfigDict(env_prefix="WEATHER_TRADER_", env_file=".env", extra="ignore")

    environment: str = "development"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    gamma_base_url: str = "https://gamma-api.polymarket.com"
    clob_base_url: str = "https://clob.polymarket.com"
    # Optional low-latency METAR accelerator. NOAA/Aviation Weather remains the
    # free source of history and the fallback when this key is absent or the
    # commercial endpoint is unavailable.
    checkwx_base_url: str = "https://api.checkwx.com"
    checkwx_api_key: SecretStr | None = None
    checkwx_daily_request_budget: int = Field(default=3_000, ge=200, le=500_000)
    # TWC Standard trial: use Currents On Demand as an independent, fast
    # comparison and trigger. It never replaces the contractual WU table.
    twc_enabled: bool = False
    twc_base_url: str = "https://api.weather.com"
    twc_api_key: SecretStr | None = None
    twc_daily_request_budget: int = Field(default=50_000, ge=1_000, le=5_000_000)
    twc_refresh_seconds: int = Field(default=5, ge=5, le=300)
    twc_priority_station_count: int = Field(default=5, ge=1, le=25)
    open_meteo_ensemble_base_url: str = "https://ensemble-api.open-meteo.com"
    open_meteo_api_key: SecretStr | None = None
    # Three numerical ensembles plus an independent AI ensemble. Keeping the
    # list configurable allows one provider model to be disabled without a
    # code release if its upstream run is delayed.
    open_meteo_ensemble_models: str = (
        "icon_seamless,gfs025,ecmwf_ifs025,google_weathernext2_ensemble"
    )
    # Subscription-cycle target: with the current dashboard total on the
    # Aug-15 → Sep-15 billing window this ceiling projects to about 4.3M
    # weighted calls. It is weighted provider usage, not raw HTTP requests.
    open_meteo_daily_weighted_call_budget: int = Field(default=140_000, ge=1_000, le=5_000_000)
    gamma_tag_slug: str = Field(default="weather", min_length=1)
    database_url: str = (
        "postgresql+asyncpg://weather_trader:change-me@localhost:5432/weather_trader"
    )
    redis_url: str = "redis://localhost:6379/0"
    discovery_interval_seconds: int = Field(default=300, ge=60)
    http_timeout_seconds: float = Field(default=10, gt=0, le=60)
    allowed_resolution_hosts: frozenset[str] = frozenset()
    execution_mode: ExecutionMode = ExecutionMode.DISABLED
    # The authenticated adapter is prepared but cannot transmit while this is
    # false. Secrets are read only from the VPS environment and never logged.
    live_execution_enabled: bool = False
    live_manual_approval: bool = False
    live_private_key: SecretStr | None = None
    live_api_key: SecretStr | None = None
    live_api_secret: SecretStr | None = None
    live_api_passphrase: SecretStr | None = None
    live_funder_address: str | None = None
    live_signature_type: int = Field(default=2, ge=0, le=3)
    live_max_total_notional: Decimal = Field(default=Decimal("10"), gt=0)
    live_max_order_notional: Decimal = Field(default=Decimal("1"), gt=0)
    # Telegram is an optional, non-blocking notification sink. Secrets stay in
    # the deployment environment and are never included in logs or API output.
    telegram_enabled: bool = False
    telegram_chat_id: str | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_api_base_url: str = "https://api.telegram.org"
    telegram_timeout_seconds: float = Field(default=8, gt=0, le=30)
    telegram_poll_seconds: float = Field(default=3, ge=1, le=60)
    telegram_daily_summary_enabled: bool = True
    telegram_daily_summary_hour: int = Field(default=23, ge=0, le=23)
    telegram_daily_summary_minute: int = Field(default=59, ge=0, le=59)
    # The one-second decision loop consumes cached books. REST reconciliation is
    # deliberately slower; real price reaction comes from the public WebSocket.
    paper_cycle_seconds: float = Field(default=1, ge=0.5, le=300)
    paper_book_reconcile_seconds: int = Field(default=30, ge=3, le=300)
    # Keep each public stream small enough to synchronize reliably, while
    # sharding the complete actionable universe across several connections.
    paper_market_stream_max_tokens: int = Field(default=400, ge=50, le=2000)
    paper_market_stream_max_connections: int = Field(default=4, ge=1, le=8)
    # Coalesce very small bursts from the public CLOB stream. This removes the
    # task-creation hot loop while preserving sub-second entry/exit reactions.
    paper_market_reactor_coalesce_ms: int = Field(default=50, ge=0, le=250)
    paper_data_loop_seconds: float = Field(default=1, ge=0.5, le=30)
    paper_signal_audit_heartbeat_seconds: int = Field(default=300, ge=60, le=3600)
    paper_signal_event_retention_hours: int = Field(default=72, ge=24, le=720)
    paper_audit_retention_hours: int = Field(default=72, ge=24, le=720)
    # PostgreSQL is an audit sink, not a dependency of the trading hot path.
    # The local aggregate checkpoint keeps the portfolio recoverable while a
    # hosted database is suspended, and the bounded queue prevents an OOM.
    paper_checkpoint_path: str = "/var/lib/weather-trader/paper-state.json"
    paper_persistence_queue_max_batches: int = Field(default=16, ge=1, le=256)
    # PostgreSQL is an audit sink. Briefly coalescing latest-state updates
    # avoids one network round trip for every order-book micro-update.
    paper_persistence_coalesce_ms: int = Field(default=500, ge=0, le=5000)
    paper_store_actionable_signal_events: bool = False
    paper_weather_refresh_seconds: int = Field(default=30, ge=10, le=900)
    # Keep a small, dynamically ranked set of stations on a faster official
    # METAR loop.  The remaining universe continues on the normal grouped
    # refresh, so first-mover latency improves without multiplying all traffic.
    paper_hot_weather_refresh_seconds: int = Field(default=3, ge=2, le=30)
    paper_hot_weather_station_count: int = Field(default=8, ge=1, le=25)
    # The contractual Weather Underground Daily Observations table is the
    # authority for monotonic certainty. METAR/CheckWX may trigger a refresh,
    # but cannot authorize an entry by itself.
    paper_require_primary_source_confirmation: bool = True
    paper_primary_source_refresh_seconds: int = Field(default=300, ge=30, le=1800)
    paper_primary_source_priority_refresh_seconds: int = Field(default=10, ge=5, le=120)
    paper_primary_source_retry_seconds: int = Field(default=90, ge=10, le=600)
    paper_primary_source_max_fetch_age_seconds: int = Field(default=360, ge=30, le=3600)
    paper_primary_source_max_disagreement_celsius: Decimal = Field(default=Decimal("0"), ge=0, le=5)
    # ZGSZ demonstrated a contractual-feed mismatch on 2026-08-20. Keep it
    # fail-closed until station-specific calibration explicitly removes it.
    paper_quarantined_station_ids: str = "ZGSZ"
    # CheckWX batches 25 ICAO stations per request. The runtime automatically
    # raises this interval when necessary to stay inside the configured daily
    # request budget (for example, about 29 seconds for one 3,000/day batch).
    paper_fast_weather_refresh_seconds: int = Field(default=5, ge=5, le=300)
    # Open positions remain auditable after they disappear from active Gamma
    # discovery. Resolution polling is intentionally outside the hot path.
    paper_market_resolution_refresh_seconds: int = Field(default=60, ge=15, le=900)
    paper_market_resolution_max_concurrency: int = Field(default=8, ge=1, le=32)
    # Shadow-live validates live-shaped order intents against current public
    # books while the execution router remains physically unable to transmit.
    paper_shadow_live_enabled: bool = True
    paper_bankroll: Decimal = Field(default=Decimal(300), gt=0)
    # Paper capital starts with $150 available to deploy and grows with every
    # realized profit. The reserve remains as a backwards-compatible state
    # field, but is disabled by default and in the VPS deployment.
    paper_deploy_limit: Decimal = Field(default=Decimal(150), gt=0)
    paper_reserve: Decimal = Field(default=Decimal(0), ge=0)
    paper_profit_deploy_share: Decimal = Field(default=Decimal("1.00"), ge=0, le=1)
    paper_profit_reserve_share: Decimal = Field(default=Decimal("0.00"), ge=0, le=1)
    paper_profit_order_share: Decimal = Field(default=Decimal("0.10"), ge=0, le=1)
    paper_max_order_notional: Decimal = Field(default=Decimal(12), gt=0)
    paper_min_order_notional: Decimal = Field(default=Decimal(10), gt=0)
    # Different temperature strikes in the same city are separate contracts;
    # this remains a per-city concentration guard, independent of the global
    # simultaneous-position setting.
    paper_max_city_notional: Decimal = Field(default=Decimal(60), gt=0)
    paper_max_city_date_notional: Decimal = Field(default=Decimal(60), gt=0)
    # Zero means unlimited simultaneous paper markets. Capital, order size,
    # daily entries, price, edge and liquidity checks remain in force.
    paper_max_open_markets: int = Field(default=0, ge=0, le=1000)
    paper_daily_entry_limit: int = Field(default=24, ge=1, le=200)
    paper_trading_timezone: str = Field(default="America/Mexico_City", min_length=1)
    # Kept opt-in in the library defaults so historical/backtest replays can
    # use their synthetic dates. When enabled, "today" is evaluated in each
    # market city's timezone, not in the operator/dashboard timezone.
    paper_current_date_only: bool = False
    paper_require_monotonic_confirmation: bool = False
    # A daily maximum/minimum cannot move backwards. Reference-style flash
    # entries may therefore treat a direct threshold breach as final without
    # waiting for an additional whole-degree cushion.
    paper_monotonic_correction_buffer: Decimal = Field(default=Decimal("0.5"), ge=0, le=5)
    paper_monotonic_flash_entry: bool = False
    # A unanimous, fresh multi-model ensemble may cross the visible ask in the
    # reference 97-98.5c lane and then rest the full exit at 99c. This does not
    # require a 99c buyer to exist before entry; the paper engine still requires
    # positive edge, executable entry depth, a fresh book and valid weather.
    paper_forecast_flash_entry: bool = True
    paper_allow_ensemble_confirmation: bool = True
    # Ensemble model runs change far more slowly than the CLOB. Ten-minute
    # refreshes preserve fresh bias calibration while staying inside a 5M
    # weighted-call monthly budget; books still react over WebSocket in <1s.
    paper_forecast_refresh_seconds: int = Field(default=600, ge=60, le=3600)
    paper_forecast_max_age_seconds: int = Field(default=900, ge=300, le=3600)
    paper_forecast_min_probability: Decimal = Field(default=Decimal("0.995"), ge=0, le=1)
    paper_forecast_min_members: int = Field(default=100, ge=20, le=500)
    paper_forecast_min_models: int = Field(default=3, ge=1, le=10)
    paper_forecast_max_bias_celsius: Decimal = Field(default=Decimal("2.5"), ge=0, le=10)
    # No artificial clock gate: the reference can enter at any local hour when
    # the forecast, price, edge, book freshness, and exit liquidity qualify.
    paper_forecast_min_local_hour_maximum: int = Field(default=0, ge=0, le=23)
    paper_forecast_min_local_hour_minimum: int = Field(default=0, ge=0, le=23)
    # The fast lane is deliberately stricter than the general paper selector.
    # It remains available as a ranking/telemetry signal, but is not a global
    # pre-entry requirement: the reference-style ensemble lane can enter on
    # fresh high-confidence data and publish the 0.99 exit afterwards.
    paper_require_fast_exit_path: bool = False
    paper_fast_exit_min_probability: Decimal = Field(default=Decimal("0.997"), ge=0, le=1)
    paper_fast_exit_min_net_edge: Decimal = Field(default=Decimal("0.01"), ge=0, le=1)
    paper_fast_exit_max_spread: Decimal = Field(default=Decimal("0.02"), ge=0, le=1)
    paper_fast_exit_max_ask: Decimal = Field(default=Decimal("0.985"), gt=0, lt=1)
    paper_fast_exit_max_weather_age_seconds: int = Field(default=1800, ge=60, le=7200)
    # Optional execution-quality gate for an intentionally sparse strategy.
    # It does not claim to predict future buyers; it only admits books already
    # close to 0.99 with a small visible ask queue that a short demand burst can
    # plausibly consume. This is stricter than meteorological correctness.
    paper_require_rapid_exit_book: bool = False
    paper_rapid_exit_min_entry_ask: Decimal = Field(default=Decimal("0.70"), gt=0, lt=1)
    paper_rapid_exit_min_best_bid: Decimal = Field(default=Decimal("0.50"), gt=0, lt=1)
    paper_rapid_exit_max_visible_queue_shares: Decimal = Field(default=Decimal(1000), gt=0)
    # A large nominal queue is acceptable only when recent BUY flow can clear
    # it quickly. A very small queue may still qualify before the first burst
    # arrives, which preserves the stale-quote observation strategy.
    paper_rapid_exit_thin_queue_shares: Decimal = Field(default=Decimal(50), ge=0)
    paper_rapid_exit_flow_window_seconds: int = Field(default=30, ge=5, le=300)
    paper_rapid_exit_max_projected_seconds: int = Field(default=60, ge=5, le=900)
    # A newly detected official report can itself be the event that creates
    # demand. During this very short window, require an irreversible threshold
    # breach but do not require BUY flow to have appeared before our entry.
    paper_first_mover_enabled: bool = True
    paper_first_mover_max_arrival_age_seconds: int = Field(default=20, ge=1, le=120)
    paper_first_mover_max_observation_lag_seconds: int = Field(default=90, ge=10, le=1800)
    # Experimental paper-only lane for a newly arrived secondary observation
    # that has crossed a strike while the contractual Daily Observations table
    # is still lagging. Two independent feeds may use normal paper sizing; a
    # single official METAR is capped near Polymarket's five-share minimum.
    paper_first_mover_secondary_enabled: bool = False
    paper_first_mover_single_source_enabled: bool = False
    paper_first_mover_single_source_max_order_notional: Decimal = Field(
        default=Decimal("5"), gt=0
    )
    paper_first_mover_single_source_probability: Decimal = Field(
        default=Decimal("0.997"), ge=0, le=1
    )
    paper_first_mover_two_source_probability: Decimal = Field(
        default=Decimal("0.999"), ge=0, le=1
    )
    paper_first_mover_single_sources: str = "noaa_aviation_weather,checkwx_metar"
    paper_first_mover_confirmation_sources: str = (
        "noaa_aviation_weather,checkwx_metar,twc_currents_on_demand"
    )
    # Keep the paper selector open to the lower-priced, high-confidence entries
    # observed in the reference feed (including ~0.71), while probability,
    # edge, liquidity and bankroll gates still protect execution.
    paper_reference_entry_floor: Decimal = Field(default=Decimal("0.70"), gt=0, lt=1)
    paper_ensemble_entry_floor: Decimal = Field(default=Decimal("0.70"), gt=0, lt=1)
    paper_monotonic_entry_floor: Decimal = Field(default=Decimal("0.70"), gt=0, lt=1)
    # Two entry lanes balance turnaround and value. Lower-priced value entries
    # are capped and require an irreversible observed threshold breach rather
    # than an ensemble forecast alone.
    paper_fast_entry_floor: Decimal = Field(default=Decimal("0.97"), gt=0, lt=1)
    # Lower-priced reference-style value entries are deliberately scarce. This
    # is a daily quota, separate from the concurrent-open-market guard below.
    # It increases opportunity without turning every 70–96c signal into an
    # entry; the normal probability, edge, book and bankroll gates still apply.
    paper_daily_value_entry_limit: int = Field(default=2, ge=0, le=10)
    paper_max_value_open_markets: int = Field(default=2, ge=0, le=20)
    # A separate, deliberately small lane catches temporary CLOB dislocations.
    # It is only available after a direct irreversible station observation;
    # ensemble-only signals can never use it.
    paper_anomaly_entry_floor: Decimal = Field(default=Decimal("0.50"), gt=0, lt=1)
    paper_anomaly_entry_ceiling: Decimal = Field(default=Decimal("0.70"), gt=0, lt=1)
    paper_max_anomaly_open_markets: int = Field(default=1, ge=0, le=5)
    paper_anomaly_max_order_notional: Decimal = Field(default=Decimal(10), gt=0)
    paper_reference_target_entry: Decimal = Field(default=Decimal("0.96"), gt=0, lt=1)
    paper_order_ttl_seconds: int = Field(default=30, ge=10, le=300)
    paper_aggressive_after_seconds: int = Field(default=5, ge=1, le=120)
    paper_max_entry_price: Decimal = Field(default=Decimal("0.985"), gt=0, lt=1)
    paper_high_confidence_min_probability: Decimal = Field(default=Decimal("0.99"), ge=0, le=1)
    paper_high_confidence_min_net_edge: Decimal = Field(default=Decimal("0.01"), ge=0, le=1)
    # Some station feeds publish hourly. A fresh ensemble can be calibrated
    # against the latest valid observation for up to one hour; older data still
    # fails closed instead of silently becoming an entry signal.
    paper_weather_max_age_seconds: int = Field(default=3600, ge=60, le=7200)
    paper_min_probability: Decimal = Field(default=Decimal("0.94"), ge=0, le=1)
    paper_min_edge: Decimal = Field(default=Decimal("0.025"), ge=0, le=1)
    paper_exit_first: Decimal = Field(default=Decimal("0.98"), gt=0, lt=1)
    paper_exit_final: Decimal = Field(default=Decimal("0.99"), gt=0, lt=1)
    # Keep this as an explicit deployment strategy override; tests and local
    # paper runs may intentionally model maker-only exits.
    # Keep this as an explicit deployment strategy override; tests and local
    # paper runs may intentionally model maker-only exits.
    paper_require_fast_exit_liquidity: bool = False
    # Once a fresh book shows a complete real bid at 0.99, use the executable
    # bid-depth path immediately. The visible maker queue is telemetry only;
    # it must not delay a fill that a live FOK sell could execute.
    paper_exit_use_immediate_bid: bool = True
    # Model the minimum time needed to confirm the entry fill and submit an
    # authenticated FOK exit. The expanded reference export contains verified
    # three-second round trips, while its normal median remains near 9s.
    paper_exit_confirmation_seconds: float = Field(default=3.0, ge=0, le=30)
    # REST reconciles every three seconds and WebSocket deltas arrive between
    # snapshots. Four seconds avoids an artificial stale gap without accepting
    # genuinely old execution data.
    paper_exit_book_max_age_seconds: float = Field(default=4.0, gt=0, le=30)
    paper_entry_book_max_age_seconds: float = Field(default=4.0, gt=0, le=30)
    paper_max_entry_spread: Decimal = Field(default=Decimal("0.02"), ge=0, le=1)
    paper_charge_exit_taker_fee: bool = True

    @field_validator("allowed_resolution_hosts", mode="before")
    @classmethod
    def parse_hosts(cls, value: str | list[str] | set[str]) -> frozenset[str]:
        if isinstance(value, str):
            return frozenset(host.strip().lower() for host in value.split(",") if host.strip())
        return frozenset(str(host).strip().lower() for host in value if str(host).strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
