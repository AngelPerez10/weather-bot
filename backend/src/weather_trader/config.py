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
    """Configuration with a hard safety boundary: real execution does not exist."""

    model_config = SettingsConfigDict(
        env_prefix="WEATHER_TRADER_", env_file=".env", extra="ignore"
    )

    environment: str = "development"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    gamma_base_url: str = "https://gamma-api.polymarket.com"
    clob_base_url: str = "https://clob.polymarket.com"
    open_meteo_ensemble_base_url: str = "https://ensemble-api.open-meteo.com"
    open_meteo_api_key: SecretStr | None = None
    # Three numerical ensembles plus an independent AI ensemble. Keeping the
    # list configurable allows one provider model to be disabled without a
    # code release if its upstream run is delayed.
    open_meteo_ensemble_models: str = (
        "icon_seamless,gfs025,ecmwf_ifs025,google_weathernext2_ensemble"
    )
    # Subscription-cycle target: with the current dashboard total on the
    # Aug-15 → Sep-15 billing window this ceiling projects to about 3.8M
    # weighted calls. It is weighted provider usage, not raw HTTP requests.
    open_meteo_daily_weighted_call_budget: int = Field(
        default=127_000, ge=1_000, le=5_000_000
    )
    gamma_tag_slug: str = Field(default="weather", min_length=1)
    database_url: str = (
        "postgresql+asyncpg://weather_trader:change-me@localhost:5432/weather_trader"
    )
    redis_url: str = "redis://localhost:6379/0"
    discovery_interval_seconds: int = Field(default=300, ge=60)
    http_timeout_seconds: float = Field(default=10, gt=0, le=60)
    allowed_resolution_hosts: frozenset[str] = frozenset()
    execution_mode: ExecutionMode = ExecutionMode.DISABLED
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
    paper_book_reconcile_seconds: int = Field(default=3, ge=3, le=300)
    # Keep each public stream small enough to synchronize reliably, while
    # sharding the complete actionable universe across several connections.
    paper_market_stream_max_tokens: int = Field(default=400, ge=50, le=2000)
    paper_market_stream_max_connections: int = Field(default=4, ge=1, le=8)
    paper_data_loop_seconds: float = Field(default=1, ge=0.5, le=30)
    paper_signal_audit_heartbeat_seconds: int = Field(default=300, ge=60, le=3600)
    paper_signal_event_retention_hours: int = Field(default=72, ge=24, le=720)
    paper_audit_retention_hours: int = Field(default=72, ge=24, le=720)
    # PostgreSQL is an audit sink, not a dependency of the trading hot path.
    # The local aggregate checkpoint keeps the portfolio recoverable while a
    # hosted database is suspended, and the bounded queue prevents an OOM.
    paper_checkpoint_path: str = "/var/lib/weather-trader/paper-state.json"
    paper_persistence_queue_max_batches: int = Field(default=16, ge=1, le=256)
    paper_store_actionable_signal_events: bool = False
    paper_weather_refresh_seconds: int = Field(default=30, ge=30, le=900)
    paper_bankroll: Decimal = Field(default=Decimal(300), gt=0)
    paper_deploy_limit: Decimal = Field(default=Decimal(120), gt=0)
    paper_reserve: Decimal = Field(default=Decimal(30), ge=0)
    paper_profit_deploy_share: Decimal = Field(default=Decimal("0.70"), ge=0, le=1)
    paper_profit_reserve_share: Decimal = Field(default=Decimal("0.30"), ge=0, le=1)
    paper_profit_order_share: Decimal = Field(default=Decimal("0.10"), ge=0, le=1)
    paper_max_order_notional: Decimal = Field(default=Decimal(12), gt=0)
    paper_min_order_notional: Decimal = Field(default=Decimal(10), gt=0)
    # Different temperature strikes in the same city are separate contracts;
    # allow two or three reference-style tickets without exceeding the global
    # deploy limit or reserve.
    paper_max_city_notional: Decimal = Field(default=Decimal(60), gt=0)
    # Keep the shadow portfolio concentrated enough to mimic the reference's
    # short-lived, high-conviction trades instead of opening every market.
    paper_max_open_markets: int = Field(default=6, ge=1, le=100)
    paper_daily_entry_limit: int = Field(default=24, ge=1, le=200)
    paper_trading_timezone: str = Field(default="America/Mexico_City", min_length=1)
    paper_require_monotonic_confirmation: bool = False
    # A daily maximum/minimum cannot move backwards. Reference-style flash
    # entries may therefore treat a direct threshold breach as final without
    # waiting for an additional whole-degree cushion.
    paper_monotonic_correction_buffer: Decimal = Field(
        default=Decimal("0.5"), ge=0, le=5
    )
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
    paper_forecast_min_probability: Decimal = Field(
        default=Decimal("0.995"), ge=0, le=1
    )
    paper_forecast_min_members: int = Field(default=100, ge=20, le=500)
    paper_forecast_min_models: int = Field(default=3, ge=1, le=10)
    paper_forecast_max_bias_celsius: Decimal = Field(
        default=Decimal("2.5"), ge=0, le=10
    )
    # No artificial clock gate: the reference can enter at any local hour when
    # the forecast, price, edge, book freshness, and exit liquidity qualify.
    paper_forecast_min_local_hour_maximum: int = Field(default=0, ge=0, le=23)
    paper_forecast_min_local_hour_minimum: int = Field(default=0, ge=0, le=23)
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
    paper_high_confidence_min_probability: Decimal = Field(
        default=Decimal("0.99"), ge=0, le=1
    )
    paper_high_confidence_min_net_edge: Decimal = Field(
        default=Decimal("0.01"), ge=0, le=1
    )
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
            return frozenset(
                host.strip().lower() for host in value.split(",") if host.strip()
            )
        return frozenset(
            str(host).strip().lower() for host in value if str(host).strip()
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
