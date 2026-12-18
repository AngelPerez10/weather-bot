from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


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
    # CheckWX only ever ran as the fast-lane fallback, mutually exclusive with
    # tgftp -- so with tgftp enabled (the normal case) a configured key sat
    # completely idle. Unlike Synoptic (US-only on the free tier), CheckWX is
    # a genuine global METAR aggregator, which is exactly the missing piece
    # for international two-source corroboration. This runs it in parallel,
    # purely as a second independent read to confirm/dispute the primary and
    # fast-lane feeds -- never as anyone's fast lane. Off by default because
    # it bills per request against the same account/budget above; turning it
    # on is a deliberate choice, not a side effect of having a key configured.
    checkwx_corroboration_enabled: bool = False
    # Full sweep of every booked station. Between sweeps a short priority tick
    # (below) re-reads only the hot stations, so a live international book gets
    # its independent second read refreshed in seconds without spending a
    # full-universe request every few seconds. The metered budget above still
    # raises the effective interval if it would otherwise be exhausted.
    checkwx_corroboration_refresh_seconds: int = Field(default=90, ge=5, le=900)
    # Between full sweeps, re-poll just the hot/priority stations at this
    # cadence. CheckWX is the required second source for most international
    # markets, so a live book there confirms ~10s faster than waiting out a
    # full sweep. Bills per request against the same budget; set to 0 to run
    # full sweeps only.
    checkwx_corroboration_priority_refresh_seconds: int = Field(
        default=3, ge=0, le=120
    )
    # TWC Standard trial: use Currents On Demand as an independent, fast
    # comparison and trigger. It never replaces the contractual WU table.
    twc_enabled: bool = False
    twc_base_url: str = "https://api.weather.com"
    twc_api_key: SecretStr | None = None
    twc_daily_request_budget: int = Field(default=50_000, ge=1_000, le=5_000_000)
    twc_refresh_seconds: int = Field(default=5, ge=5, le=300)
    twc_priority_station_count: int = Field(default=5, ge=1, le=25)
    # Synoptic measured 500-650s behind the observation on the same US
    # reports -- slower than the METAR text pipeline already in use -- so it
    # is not a speed source. It is wired purely to give the two-source and
    # sealed-single-source confirmation lanes a second, independent US-station
    # feed to corroborate against. Free-tier accounts only cover US stations.
    synoptic_enabled: bool = False
    synoptic_base_url: str = "https://api.synopticdata.com/v2"
    synoptic_token: SecretStr | None = None
    synoptic_refresh_seconds: int = Field(default=60, ge=15, le=900)
    # How often the per-station week of completed daily extremes (the input
    # to `recent_history_contradicts_forecast`) is rebuilt from the METAR
    # archive. Completed days do not change, so once an hour is plenty.
    recent_history_refresh_seconds: int = Field(default=3600, ge=300, le=86400)
    # api.weather.gov is the data behind the weather.gov timeseries page that
    # those markets name as their resolution source, and it publishes roughly
    # every five minutes instead of the METAR half-hour. It is contractual for
    # them, not a comparison feed, so it gets its own cache rather than the
    # shared observation cache, whose key is (station, observed_at) and would
    # otherwise let an NWS row and a METAR row for the same minute overwrite
    # each other and fabricate first-mover events.
    nws_enabled: bool = True
    nws_base_url: str = "https://api.weather.gov"
    nws_refresh_seconds: int = Field(default=60, ge=15, le=900)
    nws_max_stations: int = Field(default=24, ge=1, le=200)
    # api.weather.gov above only serves US ("K") stations, yet every non-US
    # city's markets still name https://www.weather.gov/wrh/timeseries?site=<ICAO>
    # as their resolution source. That page is a JS viewer over Synoptic's
    # stations/timeseries endpoint, using a long-lived public token weather.gov
    # ships in the page itself; unlike the Synoptic free tier it resolves global
    # ICAOs. Routing the international timeseries markets to that same feed gives
    # them a real contractual confirmation instead of leaving them METAR-only.
    # The token is published openly by weather.gov (source/wrh/apiKey.js), not a
    # secret, but stays overridable via the environment.
    weather_gov_timeseries_enabled: bool = True
    weather_gov_timeseries_base_url: str = "https://api.synopticdata.com/v2"
    weather_gov_timeseries_token: str = "7c76618b66c74aee913bdbae4b448bdd"
    # Opt-in only: when true and `synoptic_token` (a real account key, not the
    # public token above) is set, this feed authenticates through that account
    # via /auth instead of the public weather.gov-scoped token -- the same
    # account already used for US-only corroboration (SynopticObservationProvider).
    # Default off because the public token already works today and a free-tier
    # account may not resolve non-US ICAOs at all; flip on to test, and flip
    # back off (no code change needed) if `paper_intl_timeseries_refresh_error`
    # shows the account's plan does not cover the stations this feed needs.
    weather_gov_timeseries_use_synoptic_account: bool = False
    # Full sweep of every international timeseries station. Lowered from 120s:
    # this is the contractual confirmation feed for non-US markets, and 120s of
    # staleness sat in front of every safety wait, so an international entry that
    # was otherwise sealed still waited up to two minutes for its own feed.
    weather_gov_timeseries_refresh_seconds: int = Field(default=60, ge=15, le=1800)
    # Priority sub-sweep: only the international stations currently in the hot
    # set (an actionable book near its daily extreme) are re-read this often, so
    # a live international market confirms on its contractual feed in ~15s
    # instead of up to a full sweep. One Synoptic request per station and only a
    # handful qualify at once, so the added traffic is minor.
    # 10s, not the 5s floor: this feed rides weather.gov's shared *public*
    # Synoptic token, so a sustained burst risks that token (or our IP) being
    # blocked and losing the international contractual feed outright. Most non-US
    # stations report every 30-60min anyway, so faster polling mostly re-pulls
    # the same rolling window; only ~10min European AWS sites see the new obs
    # meaningfully sooner. 5s stays as headroom.
    weather_gov_timeseries_priority_refresh_seconds: int = Field(
        default=10, ge=5, le=120
    )
    weather_gov_timeseries_max_stations: int = Field(default=48, ge=1, le=200)
    # Hong Kong Observatory open data: the contract's own instrument for the
    # Hong Kong markets (Absolute Daily Max/Min, tenths of a degree). The CSVs
    # refresh every minute and answer 304 when unchanged, so a few-second poll
    # is cheap; it only runs while a Hong Kong market is live for its local day.
    hko_enabled: bool = True
    hko_refresh_seconds: int = Field(default=5, ge=2, le=60)
    # NOAA National Blend of Models hourly guidance (NBH): free fallback for
    # the forecast lane when Open-Meteo has no forecast for a station's running
    # day (free quota exhausted, outage). Covers US stations and some others
    # (Panama MPMG). Each new cycle is a ~28 MB download (no gzip/Range), done
    # at most once per hourly cycle. Off by default; run-local.ps1 enables it.
    nbm_enabled: bool = False
    nbm_base_url: str = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/blend/prod"
    # How often to check for a newer cycle; forecasts are rebuilt from the held
    # cycle against the live observations every nbm_rebuild_seconds.
    nbm_refresh_seconds: int = Field(default=900, ge=300, le=3600)
    nbm_rebuild_seconds: int = Field(default=60, ge=15, le=900)
    nbm_max_cycle_age_seconds: int = Field(default=10_800, ge=3600, le=21_600)
    # NBM's TSD is known to run tight; never let one hour claim less spread.
    nbm_sigma_floor_fahrenheit: Decimal = Field(default=Decimal("1.5"), ge=0, le=10)
    # Uncalibrated source: a forecast-lane entry backed only by NBM needs at
    # least this probability (never less than the lane's own floor).
    paper_nbm_entry_min_probability: Decimal = Field(
        default=Decimal("0.97"), ge=Decimal("0.5"), le=1
    )
    # A spec cannot drop primary_source_unverified until the exact resolution
    # URL has been proven reachable. Discovery stays offline, so this health
    # check runs beside it and its verdict is cached for this long.
    resolution_source_verify_ttl_seconds: int = Field(default=1800, ge=60, le=86400)
    resolution_source_retry_seconds: int = Field(default=60, ge=30, le=1800)
    resolution_source_verify_concurrency: int = Field(default=8, ge=1, le=32)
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
    # PostgreSQL is a best-effort audit mirror; the local checkpoint is the
    # source of truth for paper state. False skips it entirely (no connection
    # attempts), e.g. on a local machine without a database server.
    database_enabled: bool = True
    database_url: str = (
        "postgresql+asyncpg://weather_trader:change-me@localhost:5432/weather_trader"
    )
    redis_url: str = "redis://localhost:6379/0"
    discovery_interval_seconds: int = Field(default=300, ge=60)
    discovery_recent_interval_seconds: int = Field(default=15, ge=5, le=300)
    discovery_recent_limit: int = Field(default=24, ge=1, le=100)
    # A refresh that never returns freezes the whole market universe without
    # raising, so the loop cannot rely on the per-request HTTP timeout alone:
    # one stuck await inside the cycle stalls discovery indefinitely and the
    # only visible symptom is a ``last_success_at`` that stops advancing.
    discovery_refresh_timeout_seconds: float = Field(default=180, gt=0, le=3600)
    http_timeout_seconds: float = Field(default=10, gt=0, le=60)
    # NoDecode: a comma-separated env/.env string is not valid JSON, which is
    # what pydantic-settings would otherwise require for a complex-typed field.
    allowed_resolution_hosts: Annotated[frozenset[str], NoDecode] = frozenset()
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
    live_max_total_notional: Decimal = Field(default=Decimal(10), gt=0)
    live_max_order_notional: Decimal = Field(default=Decimal(1), gt=0)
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
    # 2026-09-12, explicit user request: the in-memory order book never drops
    # a terminal (FILLED/EXPIRED/CANCELLED) order on its own -- documented as
    # known debt since 2026-09-06 (see `_VersionedOrders`) -- and today's own
    # first_mover/sealed-maker speed fix (300s TTL -> 30s) multiplies how many
    # terminal orders pile up per hour by roughly 10x. Every read of that dict
    # (`_reserved_for_orders`, `_entered_markets_today`, the daily counts, the
    # preemption scan, and the checkpoint/API serialization that dominates the
    # profiler) pays for its full size regardless of whether the old entries
    # still matter -- measured climbing from ~23k to ~40k orders within one
    # session and the cycle time from ~100ms to ~5s alongside it. Postgres
    # already keeps the permanent, unabridged audit trail, so pruning the
    # live process's own copy loses no history.
    paper_order_retention_hours: int = Field(default=48, ge=1, le=720)
    # How often the prune sweep actually runs, independent of the fast
    # per-cycle cadence -- scanning even the (now smaller) dict every single
    # cycle would just trade one frequent cost for another.
    paper_order_prune_seconds: int = Field(default=300, ge=30, le=3600)
    # Keep each public stream small enough to synchronize reliably, while
    # sharding the complete actionable universe across several connections.
    # 400 per connection is what synchronizes reliably; the connection count is
    # what must cover the universe. The measured candidate universe is ~2,112
    # tokens, so a 5-connection budget of 2,000 left the ranking path silently
    # dropping the remainder. A market with no book reads as ask=1.00, which
    # then rejects as a wide spread rather than as missing data, so the loss
    # was invisible in the rejection counters.
    paper_market_stream_max_tokens: int = Field(default=400, ge=50, le=2000)
    paper_market_stream_max_connections: int = Field(default=8, ge=1, le=8)
    # Coalesce very small bursts from the public CLOB stream. This removes the
    # task-creation hot loop while preserving sub-second entry/exit reactions.
    paper_market_reactor_coalesce_ms: int = Field(default=50, ge=0, le=250)
    paper_data_loop_seconds: float = Field(default=1, ge=0.5, le=30)
    paper_signal_audit_heartbeat_seconds: int = Field(default=300, ge=60, le=3600)
    paper_decision_journal_path: str | None = None
    # JSONL race log (analysis/race_log.py): book state of each bin's
    # winning token the instant a report first decides it. Off when unset.
    paper_race_log_path: str | None = None
    paper_confirmation_study_path: str | None = None
    # Rejected hourly samples older than this are pruned from the local audit
    # journal (it grew ~65 MB per running day); authorized samples and closed
    # trades are kept.
    paper_decision_journal_rejected_retention_hours: int = Field(default=72, ge=6, le=24 * 60)
    paper_signal_event_retention_hours: int = Field(default=72, ge=24, le=720)
    # 2026-09-06: 72 -> 24. The pruning itself (`PaperRepository.prune_paper_history`,
    # runs hourly from runtime.py) was always working correctly -- the DB that
    # filled its free 1GB Render disk did so because 72h of orders/signals/fills
    # at today's volume (first-mover firing again, London added, a lower entry
    # margin generating more attempts) is itself large: `orders` alone was
    # ~376MB of the ~806MB that filled the disk, and it scales with the
    # retention window, not with total lifetime. Lowering to the schema floor
    # (24h) cuts that portion to roughly a third while still keeping a full
    # day of audit history to diagnose against. The two tables that do NOT
    # shrink with this knob (`resolution_specs`, `rule_versions` -- one row
    # per distinct market/rule-version, not time-windowed) will keep growing
    # slowly as new markets are discovered; revisit if the DB approaches its
    # cap again with this at the floor.
    paper_audit_retention_hours: int = Field(default=24, ge=24, le=720)
    # PostgreSQL is an audit sink, not a dependency of the trading hot path.
    # The local aggregate checkpoint keeps the portfolio recoverable while a
    # hosted database is suspended, and the bounded queue prevents an OOM.
    paper_checkpoint_path: str = "/var/lib/weather-trader/paper-state.json"
    # --- Mirror lane (2026-09-15): follow forecast-style leader wallets in
    # paper and measure how much of their per-position return survives our
    # lag. See paper/mirror.py and AGENTS.md (s). Wallets are comma-separated
    # proxy addresses; the default is the wallet the three-day census found
    # (9 straight profitable days, 18h median holds, 80% of sold positions
    # winning). Scale = our size as a fraction of the leader's fill size.
    # 2026-09-15: off by default -- the user does not want to copy anyone;
    # kept as an optional benchmark. See paper/mirror.py.
    mirror_enabled: bool = False
    mirror_wallets: str = "0xbf13934a1fec7d3211fc15c138d84ac2a691b91a"
    mirror_poll_seconds: int = Field(default=30, ge=10, le=600)
    mirror_budget: Decimal = Field(default=Decimal(300), gt=0)
    mirror_scale: Decimal = Field(default=Decimal("0.25"), gt=0, le=10)
    mirror_min_notional: Decimal = Field(default=Decimal(2), gt=0)
    mirror_max_notional: Decimal = Field(default=Decimal(25), gt=0)
    mirror_max_slippage: Decimal = Field(default=Decimal("0.02"), ge=0, le=1)
    mirror_max_trade_age_seconds: int = Field(default=180, ge=30, le=3600)
    mirror_checkpoint_path: str = "/var/lib/weather-trader/mirror-state.json"
    # --- Distribution lane (2026-09-15): THE strategy. Buy the probable bins
    # of each temperature event cheaply (mostly the day before) using our own
    # ensemble, sell as the market converges, cut dying bins. See
    # paper/distribution.py and AGENTS.md (t). The legacy engine lanes are
    # switched off with paper_engine_entries_enabled=False.
    distribution_enabled: bool = True
    distribution_poll_seconds: int = Field(default=60, ge=15, le=600)
    distribution_budget: Decimal = Field(default=Decimal(300), gt=0)
    distribution_event_budget: Decimal = Field(default=Decimal(30), gt=0)
    distribution_max_position_notional: Decimal = Field(default=Decimal(20), gt=0)
    distribution_min_notional: Decimal = Field(default=Decimal(2), gt=0)
    distribution_max_bins_per_event: int = Field(default=3, ge=1, le=6)
    distribution_min_probability: Decimal = Field(default=Decimal("0.20"), ge=0, le=1)
    distribution_max_entry_price: Decimal = Field(default=Decimal("0.70"), gt=0, lt=1)
    distribution_min_expected_return: Decimal = Field(default=Decimal("0.30"), ge=0, le=10)
    distribution_take_profit_bid: Decimal = Field(default=Decimal("0.90"), gt=0, le=1)
    distribution_overpriced_margin: Decimal = Field(default=Decimal("0.15"), ge=0, le=1)
    distribution_cut_probability: Decimal = Field(default=Decimal("0.10"), ge=0, le=1)
    # Pace: at most this many new events per cycle, and never let open cost
    # exceed this share of the budget -- the first pass (2026-09-15) went
    # all-in on 16 events in two minutes on one forecast run.
    distribution_max_events_per_cycle: int = Field(default=3, ge=1, le=50)
    distribution_max_open_fraction: Decimal = Field(default=Decimal("0.75"), gt=0, le=1)
    # "Too good to be true" gate: when the market prices a bin at a tenth of
    # our probability, the likelier explanation is our error, not theirs
    # (2026-09-15: Miami 86-87F at 0.06 against our 35% -- KMIA runs ~2C above
    # the grid and the market knew). Skip above this expected return.
    distribution_max_expected_return: Decimal = Field(default=Decimal("2.5"), gt=0, le=100)
    # Per-station climatological bias (observed extreme minus raw ensemble
    # median over the last N complete local days) applied to tomorrow's
    # members before pricing bins. Refreshed daily from the ensemble archive.
    distribution_station_bias_days: int = Field(default=7, ge=0, le=14)
    distribution_station_bias_max_celsius: Decimal = Field(default=Decimal(3), ge=0, le=10)
    distribution_checkpoint_path: str = "/var/lib/weather-trader/distribution-state.json"
    # Master switch for every legacy entry lane in the paper engine
    # (probabilistic, sealed maker, first mover, anomaly, hold-to-resolution).
    # Exits/settlement of any existing position keep working.
    paper_engine_entries_enabled: bool = True
    # The observation cache (every METAR/synoptic row of the last 54h) used to
    # live only in memory, so each restart wiped the day's running extremes
    # and the secondary sources re-derived "today's minimum" from whatever
    # arrived after the restart (KAUS 2026-09-12: secondary min 25.6C against
    # a true 24.0C, hours of spurious primary/secondary disagreement). It is
    # now snapshotted to its own file on a slow cadence and restored at boot
    # under the same 54h age cutoff the ingest path applies. Empty string
    # disables the snapshot (tests).
    weather_cache_checkpoint_path: str = "/var/lib/weather-trader/weather-cache.json"
    weather_cache_checkpoint_seconds: int = Field(default=60, ge=5, le=3600)
    # 16 slots overflowed against a ~1.5s hosted-database round trip: bursts of
    # book updates filled the queue faster than it drained and the oldest
    # batches were dropped, leaving gaps in the signal audit trail the
    # diagnostics read. Batches are small and the drain now empties the whole
    # queue per write, so the deeper buffer costs little and drops nothing.
    paper_persistence_queue_max_batches: int = Field(default=64, ge=1, le=256)
    # PostgreSQL is an audit sink. Briefly coalescing latest-state updates
    # avoids one network round trip for every order-book micro-update.
    paper_persistence_coalesce_ms: int = Field(default=500, ge=0, le=5000)
    # How often the aggregate state blob is mirrored into the audit database.
    # `_restore_paper` reads the LOCAL checkpoint file first and only falls back
    # to this row when that file is missing, so this is a secondary backup --
    # yet it was being rewritten on every persistence batch. Measured
    # 2026-09-06: the blob is 2.78MB (it carries every order, position and
    # closed trade), which is what made a single persistence round trip take
    # 1-6s, back the queue up to its 16-batch cap and drop batches outright.
    # The local checkpoint keeps its own (frequent) cadence; losing up to this
    # many seconds of freshness only matters in the case where the VPS file is
    # lost too, where staleness is the least of the problems.
    paper_state_db_backup_seconds: int = Field(default=60, ge=0, le=3600)
    paper_store_actionable_signal_events: bool = False
    paper_weather_refresh_seconds: int = Field(default=10, ge=3, le=900)
    # Keep a small, dynamically ranked set of stations on a faster official
    # METAR loop.  The remaining universe continues on the normal grouped
    # refresh, so first-mover latency improves without multiplying all traffic.
    # 2s is the floor: a METAR publishes ~once an hour, so a faster poll only
    # shrinks the "published -> noticed" gap (already <3s) and otherwise just
    # collects more 304s. Below 2s the sustained request rate against the free
    # public NWS text server risks an IP block, which would cost the fast lane
    # entirely -- a net slowdown.
    paper_hot_weather_refresh_seconds: int = Field(default=2, ge=2, le=30)
    # Widened from 8 -> 14 -> 20: whenever more books were actionable at once
    # than there were slots, the overflow dropped to the 15s fast loop and lost
    # the first-mover race on a freshly published METAR. tgftp requests are
    # conditional (304 for an unchanged station file) so a 20-station 2s loop is
    # still ~10 mostly-empty req/s on a static NWS server; the ranking in
    # _priority_observation_station_ids keeps the most executable books in the
    # slots. 25 is the ceiling and is deliberately left as headroom, not default.
    paper_hot_weather_station_count: int = Field(default=20, ge=1, le=25)
    # Publish-window polling: a station's routine METAR lands at roughly the same
    # minute of every hour, and only the book-ranked hot set is polled every 2s;
    # every other station waits up to 15s. Learning each station's receipt minute
    # lets the 2s loop watch *any* station for the few minutes it is about to
    # publish, which shortens "published -> noticed" across the whole universe
    # while spending fewer requests than a permanent wider hot set. The extra
    # stations are capped so the loop stays inside the request rate this lane
    # was already sized for (tgftp is a free public server).
    paper_hot_weather_window_enabled: bool = True
    paper_hot_weather_window_max_stations: int = Field(default=12, ge=0, le=48)
    paper_hot_weather_window_before_minutes: int = Field(default=2, ge=0, le=10)
    paper_hot_weather_window_after_minutes: int = Field(default=6, ge=1, le=20)
    paper_hot_weather_window_min_samples: int = Field(default=2, ge=1, le=12)
    paper_actionable_station_promotion_seconds: int = Field(
        default=180, ge=30, le=900
    )
    # The contractual Weather Underground Daily Observations table is the
    # authority for monotonic certainty. METAR/CheckWX may trigger a refresh,
    # but cannot authorize an entry by itself.
    paper_require_primary_source_confirmation: bool = True
    # Require a decisive observation from the contract itself, including
    # while an entry is pending. Forecast and secondary shortcuts cannot waive it.
    paper_require_contractual_seal: bool = False
    paper_primary_source_refresh_seconds: int = Field(default=300, ge=30, le=1800)
    paper_primary_source_priority_refresh_seconds: int = Field(default=10, ge=5, le=120)
    paper_primary_source_retry_seconds: int = Field(default=90, ge=10, le=600)
    paper_primary_source_max_fetch_age_seconds: int = Field(default=360, ge=30, le=3600)
    paper_primary_source_max_disagreement_celsius: Decimal = Field(default=Decimal(0), ge=0, le=5)
    # ZGSZ demonstrated a contractual-feed mismatch on 2026-08-20. Keep it
    # fail-closed until station-specific calibration explicitly removes it.
    paper_quarantined_station_ids: str = "ZGSZ"
    # Floor for the fast lane. A metered provider raises it further so its own
    # daily quota lasts the day; an unmetered one polls at exactly this rate.
    # tgftp spends one request per station rather than one per batch, so this
    # trades granularity for breadth: it sits ~60s ahead of the AWC API, and
    # 15s costs ~5s of that lead while letting the same request budget cover
    # every station instead of a quarter of them. The 3s hot lane still carries
    # the highest-priority stations, so the fastest tier is unaffected.
    paper_fast_weather_refresh_seconds: int = Field(default=15, ge=3, le=300)
    # Concentrate the constrained CheckWX budget on the live books most likely
    # to become entries. NOAA still covers the complete station universe.
    paper_fast_weather_station_count: int = Field(default=25, ge=1, le=200)
    # The NWS raw-text server publishes straight out of the text pipeline and
    # measured 21-87s ahead of the aviationweather.gov API on the same reports,
    # at no cost, so it takes the fast lane ahead of CheckWX by default. It
    # spends one conditional request per station instead of one per batch, so
    # its polled set stays deliberately smaller than the metered lane's.
    tgftp_enabled: bool = True
    tgftp_base_url: str = "https://tgftp.nws.noaa.gov"
    # The reference trader works 48 cities; anything outside this set falls back
    # to the AWC API and gives up the tgftp lead entirely.
    tgftp_station_count: int = Field(default=48, ge=1, le=48)
    # Whole-world tail of the NWS hourly cycle files (weather/tgftp_cycle.py):
    # one ranged request per file per poll covers EVERY station, cutting the
    # published -> noticed gap from a measured ~46 s median to ~1-2 s.
    tgftp_cycle_enabled: bool = True
    tgftp_cycle_poll_seconds: float = Field(default=1.0, ge=0.5, le=30)
    # Open positions remain auditable after they disappear from active Gamma
    # discovery. Resolution polling is intentionally outside the hot path.
    paper_market_resolution_refresh_seconds: int = Field(default=60, ge=15, le=900)
    paper_market_resolution_max_concurrency: int = Field(default=8, ge=1, le=32)
    # Shadow-live validates live-shaped order intents against current public
    # books while the execution router remains physically unable to transmit.
    paper_shadow_live_enabled: bool = True
    paper_bankroll: Decimal = Field(default=Decimal(300), gt=0)
    # Only a checkpoint with this explicit starting balance may receive a
    # one-time contribution up to paper_bankroll. Never infer it from P&L.
    paper_bankroll_top_up_from: Decimal | None = Field(default=None, gt=0)
    paper_daily_loss_fraction: Decimal = Field(default=Decimal("0.05"), gt=0, le=1)
    # In the local profile, include all entry commitments in the daily limit.
    paper_limit_open_daily_risk: bool = False
    # Maximum ticket = daily risk / slots. The overall budget is still shared.
    paper_daily_risk_slots: int = Field(default=1, ge=1, le=1000)
    paper_deploy_limit: Decimal = Field(default=Decimal(150), gt=0)
    paper_reserve: Decimal = Field(default=Decimal(0), ge=0)
    paper_profit_deploy_share: Decimal = Field(default=Decimal("1.00"), ge=0, le=1)
    paper_profit_reserve_share: Decimal = Field(default=Decimal("0.00"), ge=0, le=1)
    paper_profit_order_share: Decimal = Field(default=Decimal("0.10"), ge=0, le=1)
    # 2026-09-07 (explicit user request): size each order by how good ITS OWN
    # edge is, not just by which lane it came from -- every signal in a lane
    # used to size to that lane's flat cap regardless of whether its net
    # edge barely cleared the lane's own minimum or cleared it several times
    # over. Linear interpolation only, floor to ceiling: a signal right at
    # the lane's own minimum required edge (`_min_edge_reference`) sizes at
    # this floor fraction of the lane's cap; a signal at 2x that minimum (or
    # more) sizes at the full cap. Set to 1.00 to disable (every signal sizes
    # at the full cap again, the pre-2026-09-07 behaviour).
    paper_edge_scaled_sizing_floor: Decimal = Field(default=Decimal("0.40"), ge=0, le=1)
    # 2026-09-21 (user request: "que vaya subiendo o bajando lo que apuesta
    # dependiendo del bank"): every per-order/per-lane/per-city cap below is
    # multiplied by current equity / paper_bankroll (see `_bankroll_scale`).
    # Before this, `_max_order_notional`/`_lane_max_order_notional` only ever
    # grew from `max(realized_pnl, 0)` -- a ratchet that floors at the base
    # cap and never gives it back, so a bank that shrank from losses kept
    # sizing as if nothing happened. Equity captures wins AND losses, so
    # sizing now genuinely tracks the bank in both directions. Floored (not
    # let run to zero) so a drawdown cannot compound into a bank too small to
    # ever size a trade large enough to recover from it.
    paper_bankroll_scale_floor: Decimal = Field(default=Decimal("0.5"), ge=0, le=1)
    paper_max_order_notional: Decimal = Field(default=Decimal(12), gt=0)
    paper_min_order_notional: Decimal = Field(default=Decimal(10), gt=0)
    # Different temperature strikes in the same city are separate contracts;
    # this remains a per-city concentration guard, independent of the global
    # simultaneous-position setting.
    # Lowered 60->30 on 2026-09-20: with realized PnL running near +$2-3 and
    # an average winning close of ~$0.25 (48 wins @ 0.99 exits), a single $60
    # position is 20-240x the edge actually banked so far and dwarfs the
    # entire realized cushion on its own (Manila 2026-09-20 opened at ~$40
    # notional and, marked to a collapsed thin bid, briefly showed more
    # unrealized drawdown than 48 wins had earned combined).
    # Raised 30->45 on 2026-09-21 (user: sizing felt too small right after a
    # metrics reset zeroed realized P&L, "tiene que ser rentable para lo que
    # gasto") now that _bankroll_scale makes every one of these caps shrink
    # automatically after a realized loss instead of only ever growing --
    # the protection the $30 cap existed for is now handled dynamically, so
    # the static ceiling can match the already-tuned lane bases (45) instead
    # of being the tightest bottleneck on every lane at once. This caps
    # single-trade and single-city-day size without touching any entry gate,
    # so it does not reduce how many signals qualify or fire -- only how
    # large the biggest ones can get relative to money actually realized.
    paper_max_city_notional: Decimal = Field(default=Decimal(45), gt=0)
    paper_max_city_date_notional: Decimal = Field(default=Decimal(45), gt=0)
    # Worst modeled loss across open inventory and pending orders for one station-day.
    paper_station_day_loss_fraction: Decimal = Field(default=Decimal(0), ge=0, le=1)
    # Zero means unlimited simultaneous paper markets. Capital, order size,
    # edge, book quality, liquidity and correlated exposure remain in force.
    paper_max_open_markets: int = Field(default=0, ge=0, le=1000)
    # Zero disables the artificial daily entry quota. A positive value remains
    # available for bounded backtests and canary runs.
    paper_daily_entry_limit: int = Field(default=0, ge=0, le=10_000)
    paper_trading_timezone: str = Field(default="America/Mexico_City", min_length=1)
    # Kept opt-in in the library defaults so historical/backtest replays can
    # use their synthetic dates. When enabled, "today" is evaluated in each
    # market city's timezone, not in the operator/dashboard timezone.
    paper_current_date_only: bool = False
    # Off by default meant the engine could enter purely on a forecast
    # ensemble's statistical probability -- a genuine prediction about a
    # temperature that hasn't happened yet -- with the same standing as an
    # entry backed by an already-recorded, irreversible daily extreme. Those
    # are fundamentally different bets: the observed-extreme lane is close to
    # a fact once corroborated (which is what today's two corroboration
    # gates protect), the ensemble lane is a forecast that can simply be
    # wrong. Required unconditionally so every entry has to be backed by an
    # actual observation of the day's extreme, not a prediction of it --
    # this cuts trade volume (no more entries before the day's extreme has
    # been recorded) in exchange for every remaining entry being as close to
    # a settled fact as this market can offer.
    paper_require_monotonic_confirmation: bool = True
    # A daily maximum/minimum cannot move backwards. Reference-style flash
    # entries may therefore treat a direct threshold breach as final without
    # waiting for an additional whole-degree cushion.
    paper_monotonic_correction_buffer: Decimal = Field(default=Decimal("0.5"), ge=0, le=5)
    # A two-sided "between X-Y" band resolves YES on a window only 1-2 degrees
    # wide, so one interim reading that rounds just past an edge must not be
    # trusted as an irreversible seal. Require a full extra degree of clearance
    # past the band before "No" counts as monotonically sealed (Seattle
    # 2026-09-02: the five-minute stream hit 69.8F on a 68-69 band while the
    # official hourly report never left 69).
    paper_bounded_monotonic_buffer: Decimal = Field(default=Decimal(1), ge=0, le=5)
    # Below this executable price, the side we would buy is telling us the
    # market is ~90%+ sure our seal is wrong. A genuine contractual,
    # hourly-filtered seal may still enter that cheap (we are simply first);
    # a seal resting only on continuous secondary feeds may not -- it waits for
    # the contractual source to agree. Set to 0 to disable the gate.
    paper_monotonic_min_market_agreement_price: Decimal = Field(
        default=Decimal("0.10"), ge=0, lt=1
    )
    paper_monotonic_flash_entry: bool = False
    # Hold-to-resolution lane. When the daily extreme is already sealed
    # (monotonic_confirmation) the outcome is a physical fact, so a live but
    # thin/wide book is only an *exit-speed* risk, not a loss risk: the position
    # is held, the stop-loss already disables itself while the station reading
    # still supports the outcome, and the resolution poller settles it at 1.00.
    # This lane therefore waives the rapid-exit / fast-exit-path book gates for
    # a sealed entry, but ONLY when it is cheap enough to keep a real margin
    # even if it has to be flipped at 0.99, and only in small size a thin book
    # can absorb. Everything else (monotonic gate, station match, primary-source
    # confirmation, quarantine, sanity veto, fresh synchronized book, max entry
    # price) still applies.
    paper_hold_to_resolution_enabled: bool = True
    paper_hold_to_resolution_max_ask: Decimal = Field(
        default=Decimal("0.94"), gt=0, lt=1
    )
    paper_hold_to_resolution_min_net_edge: Decimal = Field(
        default=Decimal("0.02"), ge=0, le=1
    )
    # 2026-09-10: 25 -> 45 (user's explicit "bet more" call, "moderado" tier).
    # This lane only opens on a monotonic seal (physical fact) and, for
    # hourly-settled markets, the contractual source -- the risk is a data
    # error, not a wrong call, so it sizes with the corroborated-seal lanes.
    paper_hold_to_resolution_max_order_notional: Decimal = Field(
        default=Decimal(45), gt=0
    )
    # Safety cap for a sealed position that never found a 99c buyer. A held
    # sealed outcome is a physical fact and normally rides to settlement at
    # 1.00 -- but if a fresh cycle shows the station reading no longer supports
    # the seal AND the position has been open past this many seconds, exit at
    # the live bid now rather than waiting for the price to also collapse below
    # the stop-loss threshold. Closes the gap where a broken seal that has not
    # yet cratered the mark sits unbounded. 0 disables. Default 2.5h.
    paper_hold_to_resolution_max_hold_seconds: int = Field(
        default=9000, ge=0, le=86_400
    )
    # A unanimous, fresh multi-model ensemble may cross an economically valid
    # visible ask and then rest the full exit at 99c. This does not
    # require a 99c buyer to exist before entry; the paper engine still requires
    # positive edge, executable entry depth, a fresh book and valid weather.
    paper_forecast_flash_entry: bool = True
    paper_allow_ensemble_confirmation: bool = True
    # Master switch for the Open-Meteo ensemble integration. Off when there is
    # no active paid subscription: skips the refresh loop entirely (no wasted
    # HTTP calls against an API key that will only ever 400) and drops
    # forecast_provider_unhealthy from shadow-live readiness, since that
    # blocker can never clear while the subscription stays lapsed. Ensemble
    # evidence is advisory-only (paper_require_monotonic_confirmation gates
    # entries independently of it), so disabling it does not change which
    # trades the monotonic/first-mover lanes take.
    paper_forecast_ensemble_enabled: bool = True
    # Ensemble model runs change far more slowly than the CLOB. Ten-minute
    # refreshes preserve fresh bias calibration while staying inside a 5M
    # weighted-call monthly budget; books still react over WebSocket in <1s.
    paper_forecast_refresh_seconds: int = Field(default=600, ge=60, le=3600)
    # Parallelism reduces wall-clock latency without increasing Open-Meteo's
    # weighted call count. Five-coordinate batches keep payloads bounded.
    paper_forecast_batch_size: int = Field(default=5, ge=1, le=10)
    paper_forecast_max_concurrency: int = Field(default=4, ge=1, le=8)
    paper_forecast_max_age_seconds: int = Field(default=900, ge=300, le=3600)
    paper_forecast_min_probability: Decimal = Field(default=Decimal("0.995"), ge=0, le=1)
    paper_forecast_min_members: int = Field(default=100, ge=20, le=500)
    paper_forecast_min_models: int = Field(default=3, ge=1, le=10)
    paper_forecast_max_bias_celsius: Decimal = Field(default=Decimal("2.5"), ge=0, le=10)
    # A "highest temperature" forecast is a guess about heat that has not
    # happened yet; before the day's warmth has developed, that guess carries
    # real error the market correctly prices in (the Madrid 33C entry at
    # 05:34 local -- market at 0.26-0.29 against a 0.997 model claim -- is the
    # case that established this). 1,074 matched reference buys on "highest"
    # markets confirm the trader waits: 10-16 local hold 89-180 entries each,
    # while every hour from 01:00-07:00 totals 9 entries combined. "lowest"
    # markets need no floor -- 87% of those 341 buys already land 00:00-06:00,
    # the overnight cooling minimum being set in real time.
    # 2026-09-08: raised 10 -> 14 (explicit user request) after Mexico City
    # (`4287098`, "25C or higher") entered "No" at 0.724/95.9% confidence at
    # 12:23 local with the reading at 21C and climbing ~1-2C every 30-60min
    # -- 4 degrees and a couple of hours from a threshold the reference data
    # above says the trader itself waits through 10-16 local to size up on.
    # 10:00 sits inside that window but too early for a fast-warming
    # afternoon still climbing toward a nearby strike; 14:00 leaves most of
    # the reference trader's own 10-16 window intact while cutting the early
    # portion of it out, trading some legitimate early entries for fewer
    # losses like this one.
    paper_forecast_min_local_hour_maximum: int = Field(default=14, ge=0, le=23)
    paper_forecast_min_local_hour_minimum: int = Field(default=0, ge=0, le=23)
    # 2026-09-07: an exact-equality bucket ("exactly N degrees") stays live
    # for the whole extreme-forming window, unlike a threshold/band, where
    # clearing the general forecast window above is enough -- a band only
    # needs the day to be plausibly headed the right direction, while an
    # exact bucket needs the extreme to actually land on one specific
    # number, which the "moderate" 80% forecast bar cannot tell from "close
    # but will keep moving." Seoul, Beijing, Qingdao (x2), Moscow, London and
    # Munich all lost the same way the same day this lane's capital was
    # raised: entered mid-morning/midday, well before the real daily
    # extreme, on that same bar. Requiring the local hour to be past the
    # typical extreme-forming window before the probabilistic lane will act
    # on an exact bucket costs some early entries but removes the population
    # that lost 8/8.
    paper_probabilistic_entry_exact_bucket_min_local_hour_maximum: int = Field(
        default=15, ge=0, le=23
    )
    paper_probabilistic_entry_exact_bucket_min_local_hour_minimum: int = Field(
        default=9, ge=0, le=23
    )
    # 2026-09-12 Munich: "highest exactly 22C" Yes, bought at 15:56 local (the
    # hour floor above had been open for 56 minutes) while the station was
    # reading 22C -- ON the number, with the peak not yet behind it. It
    # printed 23C twenty-four minutes later and the position went to 0.001
    # (-$4.99). The same evening: Atlanta "84-85F" No bought at 11:47 local
    # (max landed on 84.0), Chicago "86-87F" No at 14:42 local on a 99.7%
    # ensemble (max landed on 87.1), Warsaw "5C or below" No at 03:31 local
    # with three hours of cooling left. Every one of them was a forecast-lane
    # entry placed while the day's extreme was still forming, and a 182-member
    # ensemble is systematically over-confident about which 1-2 degree bin
    # the extreme lands in. The clock cannot tell "the extreme is in" from
    # "still forming"; the thermometer can: EVERY probabilistic-lane entry
    # (Yes or No, any bin shape) now also needs the current reading to have
    # retreated from the day's running extreme by at least this many degrees
    # (in the market's own unit) and to have stayed there this long. Sealed
    # entries are unaffected (their extreme is already recorded). This turns
    # the lane into "bet on the forecast only once the day has visibly turned",
    # which costs most of its early entries and is the user's explicit choice
    # of win rate over volume.
    # 2026-09-12 Panama: "highest 33C or higher" No, bought on a 98% ensemble
    # while the same station had printed 34C four days earlier. A forecast
    # that confident against a climate that contradicted it this week does
    # not deserve that confidence, and the user's standing rule is that one
    # loss erases twenty wins. A probabilistic-lane No is now vetoed when the
    # station's own extreme on any of the last N local days would have made
    # the Yes side true (`recent_history_contradicts_forecast`). Sealed
    # entries are untouched: a recorded, irreversible reading is evidence of
    # a different order than a forecast. Days are counted in the station's
    # local time and never include the market's own day (that is what the
    # live extrema are for). Zero days disables.
    paper_probabilistic_recent_history_days: int = Field(default=7, ge=0, le=30)
    # 2026-09-13 Warsaw: "5C or below" No on a 99.7% ensemble whose members
    # put the night's minimum at 11-13C while the airport was already reading
    # 7C in fog. A member whose forecast extreme has ALREADY been beaten by
    # the day's running extreme is proven wrong -- the real minimum can only
    # go lower, the real maximum only higher -- and once more than this share
    # of the ensemble is in that state the forecast is not tracking today and
    # its confidence means nothing. Probabilistic-lane entries are vetoed
    # (`ensemble_off_track_vs_observations`); sealed entries never depend on
    # the forecast and are untouched. 1.0 disables.
    paper_probabilistic_max_ensemble_share_already_wrong: Decimal = Field(
        default=Decimal("0.25"), ge=0, le=1
    )
    # 2026-11-24 Atlanta: "64-65F" No bought at 10:08 local on a 99.2%
    # forecast; an hour later the station (60F) had already beaten the
    # members and this very check flagged the forecast as off track, but it
    # only blocked NEW entries -- the open position rode to settlement and
    # lost -$10.24 when the maximum landed on 64.04F. An open forecast-lane
    # position whose forecast the observations have disproven is now sold at
    # the best bid (`forecast_off_track_exit`), unless the miss can only help
    # it (e.g. "X or higher" Yes on a day running hotter than forecast) or the
    # reading has already sealed it. A bid more than
    # `paper_probabilistic_off_track_exit_max_loss` under the entry is an air
    # pocket: the exit rests at that floor instead of dumping into it.
    paper_probabilistic_off_track_exit_enabled: bool = True
    paper_probabilistic_off_track_exit_max_loss: Decimal = Field(
        default=Decimal("0.20"), ge=0, le=1
    )
    # 2026-11-24 Madrid: "highest exactly 8C" Yes at 0.89 -- the peak had been
    # behind it for 77 minutes, then a late warm front printed 9C. A Yes on an
    # exact bucket wins cents and loses the whole stake (history: 19 of 20
    # won, net -$0.87). The forecast lane no longer buys them; a sealed
    # (monotonic) entry is unaffected and No on exact buckets is unchanged.
    paper_probabilistic_exact_bucket_yes_enabled: bool = False
    # 2026-09-14: OFF by default. Measured over two full days (2,244 resolved
    # markets, 7,117 real fills): waiting for the reversal left the lane with
    # 2 entries/day and no margin (by then the market had repriced), while
    # the money in these markets changes hands at 0.70-0.90 in the afternoon
    # BEFORE the extreme is in. The lane now enters in that window again and
    # bounds its losses with the price stop below instead of trying to be
    # certain. Set True to restore the "only after the day has turned" mode.
    paper_probabilistic_extreme_reversal_enabled: bool = False
    # 2026-09-14: a No on a bin the forecast itself sits on or next to is the
    # signature of every forecast-lane loss (Atlanta 84-85F with the ensemble
    # at ~86, Chicago 86-87F at ~88, Munich exactly-22 at 22): a 182-member
    # ensemble is over-confident about 1-2 degree bins near its own centre.
    # Require the ensemble median extreme to sit at least this many degrees
    # (market unit) away from the nearest edge of the bin a No bet needs to
    # miss. Yes bets (which need the centre INSIDE the bin) are not judged.
    # Zero disables.
    paper_probabilistic_min_forecast_center_distance_degrees: Decimal = Field(
        default=Decimal(2), ge=0, le=10
    )
    # Seattle 2026-09-13 10:09 local: the overnight plateau (55F until dawn,
    # 54F after) satisfied the reversal test hours before the afternoon peak
    # the market is actually about -- a morning dip is not the day's extreme
    # passing. The reversal only counts once the local clock is past the
    # hour before which the real extreme essentially never forms: 14h for a
    # maximum, 5h for a minimum. Independent of paper_forecast_min_local_hour_*
    # (10h in production), which gates the forecast lane as a whole.
    paper_probabilistic_extreme_reversal_min_local_hour_maximum: int = Field(
        default=14, ge=0, le=23
    )
    paper_probabilistic_extreme_reversal_min_local_hour_minimum: int = Field(
        default=5, ge=0, le=23
    )
    paper_probabilistic_extreme_reversal_degrees: Decimal = Field(
        default=Decimal(1), ge=0, le=5
    )
    paper_probabilistic_extreme_reversal_seconds: int = Field(
        default=1800, ge=0, le=21600
    )
    # --- Ensemble as an advisory-only aid. Neither setting below can authorize
    # an entry; the monotonic/primary/corroboration/edge/book gates are
    # untouched. They only change polling priority and can *withhold* an
    # already-suspect uncorroborated reading. ---
    # (1) Hot-lane pre-positioning: when the ensemble is already highly
    # confident about an outcome the CLOB has not priced, promote that
    # station into the 3s observation lane so the real sealed reading is
    # picked up faster. Pure latency; worst case is a few wasted polls.
    paper_forecast_hot_promotion_enabled: bool = True
    paper_forecast_hot_promotion_probability: Decimal = Field(
        default=Decimal("0.90"), ge=0, le=1
    )
    # Hard cap on how many of the hot-lane slots the ensemble may claim, so a
    # broadly-confident forecast can never crowd out the stations whose real
    # order books are actually moving. The most confident few win the slots.
    paper_forecast_hot_promotion_max_stations: int = Field(default=3, ge=0, le=25)
    paper_forecast_hot_promotion_min_ask: Decimal = Field(
        default=Decimal("0.03"), gt=0, lt=1
    )
    paper_forecast_hot_promotion_max_ask: Decimal = Field(
        default=Decimal("0.97"), gt=0, lt=1
    )
    # (2) Sanity veto: when the only thing carrying an entry is one
    # uncorroborated station reading (the KHOU/ZGSZ single-source shape) and a
    # fresh ensemble puts that candidate's own outcome below this floor, treat
    # the reading as a possible data error and withhold it until a second
    # independent source agrees. Strictly subtractive -- it can only block
    # such an entry, never allow one, and never touches a primary- or
    # two-source-confirmed reading. A stale or thin ensemble disables it.
    paper_forecast_sanity_veto_enabled: bool = True
    paper_forecast_sanity_veto_min_outcome_probability: Decimal = Field(
        default=Decimal("0.15"), ge=0, le=1
    )
    paper_forecast_sanity_veto_min_members: int = Field(default=100, ge=20, le=500)
    # The fast lane is deliberately stricter than the general paper selector.
    # It remains available as a ranking/telemetry signal, but is not a global
    # pre-entry requirement: the reference-style ensemble lane can enter on
    # fresh high-confidence data and publish the 0.99 exit afterwards.
    paper_require_fast_exit_path: bool = False
    paper_fast_exit_min_probability: Decimal = Field(default=Decimal("0.997"), ge=0, le=1)
    paper_fast_exit_min_net_edge: Decimal = Field(default=Decimal("0.01"), ge=0, le=1)
    paper_fast_exit_max_spread: Decimal = Field(default=Decimal("0.02"), ge=0, le=1)
    paper_fast_exit_max_ask: Decimal = Field(default=Decimal("0.999"), gt=0, lt=1)
    paper_fast_exit_max_weather_age_seconds: int = Field(default=1800, ge=60, le=7200)
    # Optional execution-quality gate for an intentionally sparse strategy.
    # It does not claim to predict future buyers; it only admits books already
    # close to 0.99 with a small visible ask queue that a short demand burst can
    # plausibly consume. This is stricter than meteorological correctness.
    paper_require_rapid_exit_book: bool = False
    paper_rapid_exit_min_entry_ask: Decimal = Field(default=Decimal("0.001"), gt=0, lt=1)
    paper_rapid_exit_min_best_bid: Decimal = Field(default=Decimal("0.001"), gt=0, lt=1)
    paper_rapid_exit_max_visible_queue_shares: Decimal = Field(default=Decimal(1000), gt=0)
    # A large nominal queue is acceptable only when recent BUY flow can clear
    # it quickly. A small queue remains useful for ranking and diagnostics, but
    # never authorizes a forecast-only entry without real 0.99 flow or a
    # calibrated passive burst model.
    paper_rapid_exit_thin_queue_shares: Decimal = Field(default=Decimal(50), ge=0)
    paper_rapid_exit_flow_window_seconds: int = Field(default=30, ge=5, le=300)
    paper_rapid_exit_max_projected_seconds: int = Field(default=60, ge=5, le=900)
    # Passive burst learning observes public books without opening a position.
    # The production override enables this gate after the passive model has
    # enough samples; library defaults remain opt-in for deterministic replays.
    paper_require_passive_burst: bool = False
    paper_passive_burst_min_samples: int = Field(default=20, ge=5, le=10_000)
    paper_passive_burst_max_contexts_per_token: int = Field(
        default=8, ge=1, le=32
    )
    paper_passive_burst_checkpoint_seconds: int = Field(
        default=30, ge=5, le=300
    )
    paper_passive_burst_observation_seconds: int = Field(default=180, ge=10, le=1800)
    paper_passive_burst_ensemble_seconds: int = Field(default=900, ge=60, le=3600)
    paper_passive_burst_history_seconds: int = Field(default=60, ge=15, le=300)
    paper_passive_burst_flow_seconds: int = Field(default=5, ge=1, le=30)
    paper_passive_burst_min_ask_discount: Decimal = Field(
        default=Decimal("0.01"), ge=0, le=1
    )
    paper_passive_burst_min_buy_acceleration: Decimal = Field(
        default=Decimal(5), ge=0
    )
    paper_passive_burst_min_queue_reduction: Decimal = Field(
        default=Decimal(5), ge=0
    )
    paper_passive_burst_min_sibling_moves: int = Field(default=1, ge=0, le=100)
    # Start passive trials only after several independent microstructure
    # changes, instead of labeling every inert public book as a failed burst.
    paper_passive_burst_min_feature_count: int = Field(default=2, ge=1, le=4)
    paper_passive_burst_min_probability_5s: Decimal = Field(
        default=Decimal("0.50"), ge=0, le=1
    )
    paper_passive_burst_min_probability_15s: Decimal = Field(
        default=Decimal("0.70"), ge=0, le=1
    )
    # A newly detected official report can itself be the event that creates
    # demand. During this very short window, require an irreversible threshold
    # breach but do not require BUY flow to have appeared before our entry.
    paper_first_mover_enabled: bool = True
    paper_first_mover_max_arrival_age_seconds: int = Field(default=20, ge=1, le=120)
    # This is a staleness check ("is the report still describing the current
    # extreme"), not the race-timing gate -- `max_arrival_age_seconds` above
    # already enforces that we processed it within 20s of our own ingestion.
    # 90s assumed near-instant reporting; most of the 49 stations are hourly
    # METAR, whose real observed-at-to-received-at lag runs 500-1900s even on
    # the fast feeds (measured live 2026-09-04/05). At 90s the first-mover
    # tier could essentially never qualify regardless of how fast the rest of
    # the pipeline reacted -- and indeed it fired zero times in the bot's
    # entire history. Raised to the schema ceiling, matching what nearly every
    # test in test_paper_engine.py already had to override to (900) to
    # exercise this path at all.
    paper_first_mover_max_observation_lag_seconds: int = Field(default=1800, ge=10, le=1800)
    # "Am I first?" and "is the outcome already sealed?" are different questions.
    # Arrival age answers the first: it decides the first-mover tier and its
    # sizing. Monotonic confirmation answers the second, and a report proving
    # the day's extreme already passed the strike stays true no matter how long
    # ago it arrived, so it gets its own, far wider budget. The observation-lag
    # ceiling below still rejects reports too stale to be the current extreme.
    paper_monotonic_confirmation_max_arrival_age_seconds: int = Field(
        default=1800, ge=1, le=21600
    )
    # Experimental paper-only lane for a newly arrived secondary observation
    # that has crossed a strike while the contractual Daily Observations table
    # is still lagging. Two independent feeds may use normal paper sizing; a
    # single official METAR is capped near Polymarket's five-share minimum.
    paper_first_mover_secondary_enabled: bool = False
    paper_first_mover_single_source_enabled: bool = False
    # ``None`` leaves the single-source lane on the general per-order cap, so it
    # grows with realized profit like every other lane instead of staying frozen
    # at a canary size. The reference trader runs this same irreversible-
    # certainty strategy at a ~$249 median ticket across 1,642 matched lots with
    # no full-notional loss, and this bot's own record is 26 for 26: the loss
    # case here needs a data error, not an unlucky outcome. Set a number to
    # re-cap the lane if it ever posts a settlement loss.
    paper_first_mover_single_source_max_order_notional: Decimal | None = Field(
        default=None, gt=0
    )
    # A *different* single-source lane from the one above: this one confirms a
    # report is still sealed up to 30 minutes after arrival (see
    # paper_monotonic_confirmation_max_arrival_age_seconds) rather than racing
    # a fresh one, and it fed full, uncapped sizing on nothing but one
    # station's word. The Houston KHOU case that established this cap is
    # exactly the "data error" scenario the comment above worried about: the
    # true low never left 77F, but one source's reading briefly implied it
    # had already fallen below the market's 76-77F band, and the resulting
    # position -- $136.79 against a market pricing that side near zero -- sat
    # entirely on that one unconfirmed reading. A second source is what
    # this bot cannot substitute for with a longer wait.
    # 2026-09-10: 10 -> 15 (user's explicit "bet more" call, "moderado" tier).
    # Still the second-smallest cap in the engine, deliberately below the
    # corroborated-seal lanes -- one late unconfirmed reading is exactly the
    # KHOU shape above, so this one only moved a little.
    paper_monotonic_single_source_max_order_notional: Decimal = Field(
        default=Decimal(15), gt=0
    )
    paper_first_mover_single_source_probability: Decimal = Field(
        default=Decimal("0.997"), ge=0, le=1
    )
    # The Austin KAUS loss (2026-08-31, -$8.16) was a single_source tier entry
    # that fired the instant one fast feed crossed the threshold, at 26c, then
    # collapsed to 5c within 44 minutes once the market made clear it
    # disagreed -- the same "trust one unconfirmed reading" shape as the NYC
    # primary-source loss, just on the secondary side. The fast feeds
    # (noaa_aviation_weather, checkwx_metar, nws_tgftp_metar, synoptic_data)
    # all refresh on a ~15s cadence and decode the same real-world METAR
    # stream independently, so a genuine threshold crossing is normally
    # picked up by a second one within a cycle or two -- promoting the entry
    # to the two_source tier's tighter pricing instead. Holding a lone
    # single-source reading for this long before it is allowed to fire alone
    # gives that second, independent confirmation a real chance to arrive
    # first; it does not block the entry past this window, only delays it.
    # Zero restores the old fire-immediately behavior.
    paper_first_mover_single_source_confirmation_seconds: float = Field(
        default=20.0, ge=0, le=120
    )
    # Mirror of the field above, applied to the primary/contractual source
    # instead of the fast secondary ones. The NYC KNYC loss was the same
    # "trust one unconfirmed reading" shape as the Austin KAUS loss, just on
    # the other side of the source split: a single Wunderground/NOAA reading
    # fired an entry instantly, with no independent source backing it up,
    # and the reading was later corrected. Holding a lone primary reading
    # for this long before it can fire alone gives a fast secondary source
    # (which refreshes on a ~15s cadence against the same real-world
    # station) a real chance to corroborate it first. Zero restores the old
    # fire-immediately behavior.
    paper_first_mover_primary_confirmation_seconds: float = Field(
        default=20.0, ge=0, le=120
    )
    paper_first_mover_two_source_probability: Decimal = Field(
        default=Decimal("0.999"), ge=0, le=1
    )
    # A monotonic call backed by genuinely independent agreement -- the
    # contractual source PLUS a fast secondary confirming it, or two fast
    # secondaries agreeing without the contractual source yet -- is better
    # evidence than any single reading alone, including the contractual one
    # by itself (which still carries this same 0.999 ceiling). This only
    # widens `_sealed_maker_ceiling`'s signal-gate-margin bound by a few
    # hundredths of a cent (2026-09-05 measurement: 0.9853 -> 0.9863 at the
    # default paper_high_confidence_min_net_edge=0.01) -- the fixed net-edge
    # requirement dominates that math regardless of how close to 1 the
    # probability gets, so this is a real but small correction, not the fix
    # for competing with resting bids at 0.995-0.999.
    paper_multi_source_corroboration_probability: Decimal = Field(
        default=Decimal("0.9995"), ge=0, le=1
    )
    # nws_tgftp_metar is the fast lane's own provider (see TgftpObservationProvider
    # in runtime.py) -- measured 5s behind NOAA's own receipt time and ahead of
    # both alternatives on the same reports -- yet it was missing from both
    # lists below, so it fed the candidate pool but could never itself confirm
    # a first-mover or two-source entry. That left both tiers at zero fires
    # across a full day even while it was the majority source of observations.
    paper_first_mover_single_sources: str = (
        "noaa_aviation_weather,checkwx_metar,nws_tgftp_metar,synoptic_data"
    )
    # A monotonic (sealed) entry needs no proof of exit demand: the outcome
    # cannot reverse, so a slow flip only locks capital rather than risking
    # it. A forecast-confirmed entry has no such guarantee -- the reference
    # trader's own ~99.5-99.9% band is still a probability, not a certainty --
    # so this lane is opt-in and capped separately from the general per-order
    # budget until it has its own settlement record.
    # Enabled to mirror the reference trader, whose real fills in the quiet
    # overnight window run 86-98c on a forecast that has not physically
    # sealed yet (current observation already clear of the band + a
    # unanimous fresh ensemble), not only on already-recorded extremes.
    # This lane is a forecast bet, not a physical certainty, so it keeps a
    # separate (larger but still bounded) size cap, an ask floor that keeps
    # it out of genuine market-disagreement territory, and a cooldown so one
    # forecast refresh cannot open several positions at once.
    paper_probabilistic_entry_enabled: bool = True
    paper_probabilistic_entry_max_order_notional: Decimal = Field(
        default=Decimal(60), gt=0
    )
    # 2026-09-04: every other lane requires ~99%+ modeled probability before
    # it will act, which means every fill only ever happens once the market
    # already agrees with us too -- diagnosed the same day as a resting bid
    # pinned at its price ceiling for 10+ hours with zero fills, competing
    # against patient capital in an already-decided book. This lane is the
    # deliberate trade-off: act on the forecast's speed advantage while the
    # market has *not yet* repriced, at a real (not near-certain) confidence
    # floor, in exchange for a real (not 1%) minimum edge and a win rate
    # meaningfully below 100%. "Moderate" default: ~75-85% expected accuracy
    # in exchange for a much larger edge per trade (formerly ~1%, now capped
    # only by this floor). Raise both together to trade volume for win rate,
    # or lower both to trade win rate for volume -- moving only one warps the
    # lane's own risk/reward instead of just its size.
    paper_probabilistic_entry_min_probability: Decimal = Field(
        default=Decimal("0.80"), ge=0, le=1
    )
    # Enforced on every forecast-only entry since 2026-11-23 (before, the
    # general gate admitted p >= 0.94 at 0.5-2.5c and this never bound).
    # 0.02 by the user's decision that day; the VPS drop-in still pins 0.05.
    paper_probabilistic_entry_min_net_edge: Decimal = Field(
        default=Decimal("0.02"), ge=0, le=1
    )
    # Below this ask, the market is not pricing "a bit uncertain" -- it is
    # pricing outright disagreement with the model's confidence claim. The
    # reference trader's own real trades bottom out near here (a $1,050
    # Denver buy at 0.77 that closed at 0.99); Madrid (0.31) and Houston
    # (0.14) were both well under it and both would have been rejected here.
    paper_probabilistic_entry_min_ask_price: Decimal = Field(
        default=Decimal("0.70"), gt=0, lt=1
    )
    # The ensemble forecast refreshes every station in one batch (see
    # paper_forecast_refresh_seconds), so without a cooldown every station it
    # newly qualifies enters in the same instant -- a real 7-city burst,
    # all sharing one forecast run's identical probability value, is what
    # established this. The reference trader's own trades run a 1,768s
    # median gap; this does not try to match that number, just to keep one
    # bad forecast refresh from opening several positions at once.
    paper_probabilistic_entry_min_interval_seconds: int = Field(
        default=90, ge=0, le=3600
    )
    # The reference trader holds thin, wide overnight books for up to an hour
    # on this shape instead of demanding a fast 0.99 flip. When true the
    # probabilistic lane waives the rapid-exit / fast-exit-path *book-speed*
    # gates the same way the sealed hold-to-resolution lane does -- the
    # data-integrity gates (source disagreement, stale/desynced book, station
    # match, resolution confidence) are never waived. Set false to keep
    # probabilistic entries behind the fast-exit book requirement.
    paper_probabilistic_entry_waive_book_gates: bool = True
    # A fast-flip entry needs a tight (<=paper_max_entry_spread) book so the
    # round trip to 0.99 is clean. A probabilistic entry is held toward
    # resolution instead, so a wider quote is slippage risk only if the
    # forecast misses and it must be exited early -- which the tighter
    # per-lane stop-loss below bounds. The reference trader's real overnight
    # fills sit on 3-5c books; this raises the spread ceiling for this lane
    # only. Set equal to paper_max_entry_spread to disable the widening.
    paper_probabilistic_entry_max_spread: Decimal = Field(
        default=Decimal("0.05"), ge=0, le=1
    )
    # 2026-09-06: DISABLED by default (was 0.12) at the user's explicit
    # request -- "que dependa del clima no del precio". A forecast position is
    # now exited when the station reading makes the outcome impossible
    # (`_position_data_contradicts_outcome`), not when the price wanders.
    # Beijing 2026-09-06 is the case that settled it: this stop cut the
    # position at -15.85% (entry 0.904, exit 0.77) while the observed maximum
    # was 31C against a 32C strike -- the bet was still live and the market
    # itself still rated it ~75% to win. At entries near 0.90 these markets
    # routinely swing 10-20 points before the weather decides anything, so a
    # 12-point band converts ordinary noise into realised losses.
    # TRADE-OFF, deliberately accepted: a genuinely wrong forecast can now
    # ride further down than 12 points before `paper_stop_loss_price` (the
    # deep absolute floor) catches it -- rarer but larger losses instead of
    # frequent small ones. Bounded by the lane's own notional cap. Set > 0 to
    # bring the drawdown band back.
    # 2026-09-14: back ON at 0.08 as the lane's real risk control, and it now
    # fires even while the ensemble still "supports" the bet -- the ensemble
    # is exactly what is wrong when a forecast entry goes bad (Chicago 86-87F
    # read 99.7% right up to the 87.1F print), so a shield keyed on it never
    # let the stop act. Losses were 100% of the stake (Atlanta -$4.45, Munich
    # -$4.99, Chicago -$5); the reference wallet's worst loss ever is 6% of
    # its stake. A sealed reading (`data_still_supports_entry`) still shields.
    paper_probabilistic_entry_max_drawdown: Decimal = Field(
        default=Decimal("0.08"), ge=0, lt=1
    )
    # An authorised probabilistic signal posted as a passive maker bid below a
    # thin overnight ask just expires unfilled. The reference trader crosses
    # the spread on this shape and holds toward resolution. When true, a
    # probabilistic entry takes the visible ask (taker), sized to available
    # depth, and a small partial fill is allowed (the per-lane drawdown stop
    # bounds it, not a fast 0.99 flip). Set false to keep it maker-only.
    paper_probabilistic_entry_taker: bool = True
    # 2026-09-15 (user's request): a forecast entry the model rates at or
    # above this probability sizes to the lane cap times the multiplier
    # ($5 -> $10 in production). Not "100% sure" -- 60/60 so far at >=99%
    # only bounds the failure rate below ~5% -- which is why it is 2x, not 10x.
    paper_probabilistic_high_confidence_probability: Decimal = Field(
        default=Decimal("0.99"), ge=0, le=1
    )
    paper_probabilistic_high_confidence_multiplier: Decimal = Field(
        default=Decimal(2), ge=1, le=10
    )
    # Automatic sizing ladder (2026-09-15, user's request): every
    # `step_wins` consecutive winning closes lift the forecast lane's caps
    # one level (x multiplier per level, up to max_level); any losing close
    # drops one level and restarts the streak. Growth is earned by results
    # and undone by the first miss, without anyone watching the screen.
    paper_sizing_ladder_step_wins: int = Field(default=25, ge=1, le=1000)
    paper_sizing_ladder_multiplier: Decimal = Field(default=Decimal("1.5"), ge=1, le=5)
    paper_sizing_ladder_max_level: int = Field(default=6, ge=0, le=20)
    paper_first_mover_confirmation_sources: str = (
        "noaa_aviation_weather,checkwx_metar,twc_currents_on_demand,"
        "nws_tgftp_metar,synoptic_data"
    )
    # These bounds now cover the complete valid CLOB price domain. Admission is
    # determined by probability, net edge after fees, fresh data, book quality,
    # liquidity and exposure rather than by an arbitrary quote band.
    paper_reference_entry_floor: Decimal = Field(default=Decimal("0.001"), gt=0, lt=1)
    paper_ensemble_entry_floor: Decimal = Field(default=Decimal("0.001"), gt=0, lt=1)
    paper_monotonic_entry_floor: Decimal = Field(default=Decimal("0.001"), gt=0, lt=1)
    # Two entry lanes balance turnaround and value. Lower-priced value entries
    # are capped and require an irreversible observed threshold breach rather
    # than an ensemble forecast alone.
    paper_fast_entry_floor: Decimal = Field(default=Decimal("0.97"), gt=0, lt=1)
    # Zero means unlimited. Positive values remain available for explicit
    # canary/backtest overrides; production paper uses the common risk gates.
    paper_daily_value_entry_limit: int = Field(default=0, ge=0, le=10_000)
    paper_max_value_open_markets: int = Field(default=0, ge=0, le=1000)
    # A separate, deliberately small lane catches temporary CLOB dislocations.
    # It is only available after a direct irreversible station observation;
    # ensemble-only signals can never use it.
    paper_anomaly_entry_floor: Decimal = Field(default=Decimal("0.001"), gt=0, lt=1)
    paper_anomaly_entry_ceiling: Decimal = Field(default=Decimal("0.70"), gt=0, lt=1)
    # 0 disables the cap entirely, so the lane must default to a bounded count:
    # this is the most speculative band and its aggregate exposure is otherwise
    # limited only by the general per-order cap, which grows with realized profit.
    paper_max_anomaly_open_markets: int = Field(default=1, ge=0, le=1000)
    paper_anomaly_max_order_notional: Decimal = Field(default=Decimal(10), gt=0)
    paper_reference_target_entry: Decimal = Field(default=Decimal("0.96"), gt=0, lt=1)
    # A book with no ask is not an absent opportunity, it is an absent seller.
    # `reference_price` used to fall back to $1.00 there, which makes net edge,
    # expected value and round-trip profit negative by construction, so a
    # sealed outcome in a one-sided book was rejected before anyone asked what
    # price we would have been happy to bid. Buenos Aires 2026-09-04: the
    # 05:00Z METAR put the day's minimum at 7C, sealing the "9C" bucket, we
    # scored it 0.999 on 8-minute-old data -- and posted nothing, because the
    # book had no ask. The reference trader was filled at 97c on their own
    # resting bid two minutes later.
    #
    # This lane prices such a market at the bid we would post instead. It is
    # only ever open on a monotonic seal, so the outcome is already a physical
    # fact and a thin book is exit-*speed* risk, not correctness risk -- the
    # same reasoning (and the same bounded notional) as the
    # hold-to-resolution lane. Set enabled=False to restore the old refusal.
    paper_sealed_maker_entry_enabled: bool = True
    # 2026-09-12: measured over the full order history, this lane had posted
    # ~17,000 bids in one day and filled none. Almost all of them rested at
    # ~0.917 in books whose best bid was already 0.997-0.999 with thousands of
    # shares queued -- the crowd had decided, and a bid 8 cents behind theirs
    # can only fill after every one of those is consumed. Meanwhile each such
    # bid reserved its notional for its TTL, and the 13 alive at any moment
    # held ~$280 of the $300 deploy limit hostage, starving the forecast lane
    # that produces ~95% of real fills. First cut allowed a 2c gap; the very
    # next cycle showed 0.99 bids under a 0.999 crowd still reserving $240,
    # because "close" is not the point -- any bid strictly below the best bid
    # sits behind the ENTIRE depth at better prices, and when our ceiling is
    # below what the crowd already pays, that depth is theirs, not ours. A
    # resting maker bid is now posted only when it would be at or above the
    # book's best bid (plus this tolerance, default none); otherwise it is
    # skipped (`maker_bid_too_far_behind_best_bid`). Set the bool to False to
    # restore the old lottery-ticket behaviour.
    paper_maker_bid_skip_when_behind_best_bid: bool = True
    paper_maker_bid_max_gap_below_best_bid: Decimal = Field(
        default=Decimal(0), ge=0, le=1
    )
    # 2026-09-10: 25 -> 45 (user's explicit "bet more" call, "moderado" tier).
    # Only ever opens on a monotonic seal, so the same reasoning (and the same
    # size band) as the hold-to-resolution lane.
    paper_sealed_maker_max_order_notional: Decimal = Field(default=Decimal(45), gt=0)
    # The sealed maker ceiling used to be the flat paper_max_entry_price
    # (0.985) -- an approximation of "one tick below where the round trip
    # against the 0.99 exit stops paying". That approximation loses every
    # queue whose existing best bid already sits between 0.985 and the real
    # breakeven (~0.989): our bid caps at 0.985, below their resting bid, and
    # never reaches the front. This edge is the actual margin required past
    # breakeven, so the ceiling is computed live from paper_exit_final and
    # the maker/taker fee curve (see PaperTradingEngine._sealed_maker_ceiling)
    # and can float with either.
    paper_sealed_maker_min_net_edge: Decimal = Field(
        default=Decimal("0.001"), ge=0, le=1
    )
    # Sealed-settlement taker: when a physically sealed outcome's only offer
    # sits at ~0.99, resting a maker bid below it just expires unfilled (nobody
    # sells a sealed winner cheap -- this is the dominant `maker_ttl_expired`
    # case). Settlement at 1.00 carries no exit fee, so taking a 0.99 ask and
    # holding still clears a small positive edge (buy 0.99 + ~0.0005 taker fee,
    # settle 1.00 -> ~+0.0095/share). Sealed-only, so this is locked capital,
    # not directional risk; a wrongly-sealed reading is still caught by the
    # active price stop-loss, and size stays under
    # paper_sealed_maker_max_order_notional. Set enabled=False to keep the
    # maker-only behaviour.
    paper_sealed_settlement_taker_enabled: bool = True
    paper_sealed_settlement_max_ask: Decimal = Field(
        default=Decimal("0.995"), gt=0, lt=1
    )
    paper_sealed_settlement_min_net_edge: Decimal = Field(
        default=Decimal("0.004"), ge=0, le=1
    )
    # 2026-09-15 (user: "meter de 99 a 100 para ganar algunas ya seguras"):
    # this taker path is exactly that, and it had been silently disabled by
    # the maker-behind-best-bid rule zeroing `sealed_maker_quote`. Re-armed
    # with its own, smaller size and a lane-wide cap: a 1% win against a 100%
    # loss needs >99% reliability, and the failure mode here is a
    # resolution-rule or data misread (Austin 08-31, Seattle 09-02), not the
    # weather -- so $20 per position and $100 in the lane until it has a
    # long clean record.
    paper_sealed_settlement_max_order_notional: Decimal = Field(default=Decimal(20), gt=0)
    paper_sealed_settlement_max_total_notional: Decimal = Field(default=Decimal(100), gt=0)
    # A resting entry bid should live as long as the evidence behind it, not on
    # an arbitrary clock. `expires_at` is already `min(ttl, weather_deadline)`,
    # so `paper_weather_max_age_seconds` bounds the order the moment the
    # observation that justified it goes stale -- that is the real deadline and
    # this one only ever cut it short. At 30s it cut it very short: 268 of 279
    # entry orders on the VPS expired `maker_ttl_expired` and only 5 ever
    # filled (1.8%), because a passive bid is filled by whichever impatient
    # seller happens along, and almost none of them arrive inside 30 seconds.
    # A longer rest is only safe alongside the revalidation in
    # `_revalidate_resting_entry`, which cancels the order the moment its
    # thesis breaks; do not raise this without that check in place.
    paper_order_ttl_seconds: int = Field(default=300, ge=10, le=3600)
    paper_aggressive_after_seconds: int = Field(default=5, ge=1, le=120)
    # first_mover_* rests a passive bid one tick above the current best bid,
    # hoping a slow seller crosses down to it before the book reprices -- then
    # waits `paper_aggressive_after_seconds` before it is even allowed to try
    # crossing the spread itself. Measured 2026-09-11 on the live VPS: 0%
    # fill rate across 10,803 first_mover_single_source and 2,595
    # first_mover_two_source orders, every single one dying to
    # maker_ttl_expired. By the time the 5s delay elapses, the ask has
    # already moved past what the net-edge check re-verifies at that moment
    # -- the edge this lane is racing to capture is gone before it is ever
    # allowed to take it. A separate, shorter default than the general
    # paper_aggressive_after_seconds lets first-mover lanes go straight to
    # checking/crossing the spread without waiting on a race they are
    # measured to never win passively.
    paper_first_mover_aggressive_after_seconds: int = Field(default=0, ge=0, le=120)
    # Same measurement, applied to the other half of the problem: a
    # first_mover_* order that does not fill in the first second or two
    # essentially never fills at all (0% across 13,398 orders, even with the
    # full paper_order_ttl_seconds=300 to work with) -- but it still reserves
    # its notional out of the shared deploy budget for the entire wait. That
    # reservation is what starved a genuinely good, fully-authorized signal
    # (Singapore, 2026-09-11, allowed=true) of any cash to size an order with
    # -- 7 first-mover orders were still holding $211 of a $215.82 budget in
    # reserve, none of which had a realistic chance of ever filling. A much
    # shorter TTL for this tier only gives up fills that were already
    # vanishingly unlikely, in exchange for freeing that cash roughly 10x
    # faster for the next signal that comes along.
    paper_first_mover_order_ttl_seconds: int = Field(default=30, ge=5, le=300)
    # 2026-09-12, explicit user request ("diseña el sistema de comparar antes de
    # repartir el dinero"): capital was landing on whichever signal happened to
    # arrive first, not the best one, because separate `_evaluate_entries`
    # calls (one per book update) never see each other's candidates to rank
    # them together. Delaying every signal by a few seconds to compare them
    # head-on would also undo the first_mover/sealed speed fix above -- so
    # this compares the other direction instead: only when a strong new
    # signal has nowhere to put its money, `_preempt_for_better_signal` checks
    # whether a weaker *resting* order (never first_mover -- those already
    # cycle out on their own) deserves its spot more, and bumps it if not.
    paper_capital_preemption_enabled: bool = True
    # How much higher the new signal's own ranking score must be than the
    # weakest eligible resting order's before it is worth the churn of
    # cancelling something already in flight. Not a small tie-breaker margin.
    paper_capital_preemption_min_score_margin: Decimal = Field(
        default=Decimal("0.10"), ge=0
    )
    # A brand-new order is protected from being preempted for this long after
    # it was submitted -- it deserves a real chance to fill before anything
    # judges it as "weak", not an instant bump the moment something else shows up.
    paper_capital_preemption_protect_seconds: int = Field(default=5, ge=0, le=120)
    # Rate limit: at most one preemption per this many seconds, so one strong
    # signal cannot cascade into cancelling several resting orders back to back.
    paper_capital_preemption_cooldown_seconds: int = Field(default=10, ge=0, le=300)
    # How far below our own resting bid the best ask has to sit before we treat
    # the book as having re-priced against us and pull the order. An ask below
    # our bid means the market is offering to sell at a price it now considers
    # better than ours, so any fill we take there is adverse by construction.
    # The margin keeps a one-tick flicker on a thin book from cancelling
    # everything; set to 0 to pull on any crossed book.
    paper_entry_reprice_cancel_margin: Decimal = Field(
        default=Decimal("0.01"), ge=0, lt=1
    )
    # Every winning trade on record entered at 98.5c or below. Above 98.89c the
    # 0.99 resting-exit fee round-trip turns net-negative even on a correct
    # call, so raising this past 0.985 only admits entries whose margin is a
    # fraction of what the bot has actually made money on.
    paper_max_entry_price: Decimal = Field(default=Decimal("0.985"), gt=0, lt=1)
    # Above 0.98 the base gate reduces to probability > ask, so an explicit
    # confidence floor stands in for the missing margin. The reference trader
    # routinely fills this style at 97-99c on a ~99.7% model read, not a
    # 99.9% one; lowering the floor to 0.997 lets that same shape through
    # while a wrong-side settlement still costs ~99c, so it stays a floor,
    # not a formality. Raise back to 0.999 to restore the strict behaviour.
    paper_strict_price_min_probability: Decimal = Field(
        default=Decimal("0.997"), ge=0, le=1
    )
    paper_high_confidence_min_probability: Decimal = Field(default=Decimal("0.99"), ge=0, le=1)
    # 2026-09-05: lowered 0.01 -> 0.005 (user's explicit call, delegated to
    # "leave it as you see best" after the algebra below was shown and
    # understood). This is the one parameter proven -- not guessed -- to cap
    # `_sealed_maker_ceiling` regardless of model confidence: at 0.01 the
    # ceiling maxes out at 0.9863 even at probability=1; at 0.005 it reaches
    # ~0.9916, which starts to overlap the low end of where the Asian/European
    # sealed-market crowd has consistently been resting (0.993-0.999,
    # confirmed across 3 separate nights). Deliberately NOT taken to 0.001
    # (~0.9958) -- that would erode the margin to almost nothing on a lane
    # whose downside (a wrongly-sealed station reading) has real precedent
    # (Seattle, Austin, Houston, NYC). Every lane's own notional cap
    # (paper_sealed_maker_max_order_notional, the first-mover caps, etc.) is
    # untouched, so a miss on this lower margin still costs a small, bounded
    # amount, not the account.
    paper_high_confidence_min_net_edge: Decimal = Field(default=Decimal("0.005"), ge=0, le=1)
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
    paper_taker_simulation_latency_ms: int = Field(default=0, ge=0, le=10_000)
    paper_max_entry_spread: Decimal = Field(default=Decimal("0.02"), ge=0, le=1)
    paper_charge_exit_taker_fee: bool = True
    # Protective exit for positions the market has repriced hard against us.
    # The 0.99 GTC exit above is a take-profit target; it never fires once a
    # position is wrong, so a bad single-source read (stale/erroneous station
    # observation) could otherwise ride uncapped to full loss at settlement.
    # This sells into the real best bid once it holds at/below the threshold
    # for the confirmation window, so one bad tick can't trigger it alone.
    #
    # A typical winning trade nets ~20-25c/share (entry ~0.79-0.91 -> exit
    # 0.99). At the old 0.05 threshold, a single loss could cost 75-90c/share
    # -- 4-5x a typical win -- because a wrong position was allowed to ride
    # almost all the way to a total loss before anything cut it. Raised to
    # 0.50 (KAUS single-source loss) so a bad trade would be cut at roughly
    # half its entry value instead.
    # 2026-09-08: lowered back to 0.20 -- 0.50 sits too close to normal
    # trading noise on these thin books, so a brief whipsaw crosses it
    # constantly. Traced 15 losses across two days to their eventual
    # settlement: 9 of them (Beijing, London, Qingdao x2, Seoul(28C),
    # Amsterdam, Shanghai, Miami, Buenos Aires -- most already covered by the
    # band-lock/forecast bridges, several not) never traded much below where
    # the 0.50 stop sold them (troughs 0.28-0.60) before settling near 1.00 --
    # pure noise, not a real reversal. The 6 genuine losses (Moscow x2,
    # Munich, Seoul(27C), Mexico City, Paris) all settled near 0 regardless
    # of where they were cut -- two of them even faked a partial bounce
    # (Mexico City to 0.71, Paris to 0.34) before resuming the fall to zero,
    # so the 45s sustained-below-floor requirement (unchanged) is what
    # actually separates the two groups, not the floor's exact depth. A
    # lower floor lets the sustained-fall confirmation keep working on a
    # genuine loss (it will cross 0.20 too, just later in the decline) while
    # giving whipsaws -- which never got that deep -- room to recover
    # instead of forcing the sale. Does not change the entry gates or how
    # many positions open, only how deep a real loss is allowed to run
    # before this backstop (not the weather-based exits, which fire first
    # when applicable) cuts it -- a worse loss on the trades that were
    # always going to lose, in exchange for far fewer forced losses on
    # trades that would have recovered.
    paper_stop_loss_enabled: bool = True
    paper_stop_loss_price: Decimal = Field(default=Decimal("0.20"), gt=0, lt=1)
    # The KLGA NYC loss showed the old 180s window let the real best bid keep
    # falling well past the 0.50 trigger before the position actually sold --
    # the exit fills at whatever the bid is *when the window closes*, not at
    # the trigger price, so a long window let a bad tape do far more damage
    # than the trigger price implied (that loss settled near 0.15/share, not
    # 0.50). Shortened to 45s so the sale locks in much closer to the
    # trigger. Still long enough that one bad tick can't fire it alone.
    paper_stop_loss_confirmation_seconds: float = Field(default=45.0, ge=0, le=3600)
    # 2026-09-14 Miami: the drawdown stop confirmed (ask dipped under the band
    # for 45s) and then EXECUTED as a market sell into the only bid in the
    # book -- a bargain-hunter at 0.51 -- realising -49% on a $25 bet that was
    # winning (minimum 78F against a 74-75F bin, the station at 88F). A loss
    # cap that can pay 49% is not a cap. The stop may now sell at market only
    # while the best bid is within this many dollars below the band
    # (entry - drawdown); further down it instead re-prices the resting exit
    # order to that floor and waits, so the worst case is bounded by design
    # (drawdown + this) rather than by whoever happens to be bidding.
    paper_stop_loss_max_slippage: Decimal = Field(default=Decimal("0.04"), ge=0, le=1)

    @field_validator("allowed_resolution_hosts", mode="before")
    @classmethod
    def parse_hosts(cls, value: str | list[str] | set[str]) -> frozenset[str]:
        if isinstance(value, str):
            return frozenset(host.strip().lower() for host in value.split(",") if host.strip())
        return frozenset(str(host).strip().lower() for host in value if str(host).strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
