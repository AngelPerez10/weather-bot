from pathlib import Path

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SNIPE_", env_file=".env", extra="ignore")

    bank_usd: float = 1000.0
    order_usd: float = 25.0
    min_ask: float = 0.98
    max_deploy_usd: float = 400.0
    min_order_usd: float = 2.5
    dynamic_sizing: bool = True
    dynamic_max_order_usd: float = 5.0
    # Bound the full-loss amount for a single certainty ticket.
    max_loss_per_trade_usd: float = 2.5
    # Push wakes the first pass immediately and the CLOB socket wakes the
    # strategy again on the first reopened ask. The timer is only a fallback.
    # Goal wakes interrupt this; keep it tight so scheduled passes also stay hot.
    poll_sec: float = 0.02
    market_refresh_sec: float = 10.0
    redeem_poll_sec: float = 1.0
    fee_bps: float = 0.0
    # CLOB V2 taker curve rates. They apply only when Gamma marks the market
    # feesEnabled; the legacy flat fee_bps remains available as a fallback.
    sports_taker_fee_rate: float = 0.05
    arb_monitor_enabled: bool = True
    # Sports fallback from Polymarket's current fee schedule. Individual
    # Gamma feeSchedule rates and feesEnabled flags take precedence per leg.
    arb_taker_fee_rate: float = 0.03
    # Surface slim opportunities in shadow while retaining the full $25
    # depth check. This does not authorize or enable live execution.
    arb_edge_buffer: float = 0.0025
    arb_near_miss_slack: float = 0.01
    arb_shadow_notional_usd: float = 25.0
    arb_scan_every_sec: float = 2.5
    # Independent same-day MLB universe for the underround scanner. Soccer
    # remains manual-only in the goal strategy.
    arb_mlb_daily_enabled: bool = True
    arb_mlb_series_id: int = 3
    arb_mlb_refresh_sec: float = 60.0
    arb_mlb_timezone: str = "America/New_York"
    # Execute validated binary underround packages in the shared paper book.
    # MULTI remains read-only until event completeness/negRisk is proven.
    arb_paper_execution_enabled: bool = True
    arb_paper_order_latency_ms: float = 150.0
    arb_paper_max_packages_per_scan: int = 1
    sports_feed_url: str = "wss://sports-api.polymarket.com/ws"
    # Optional external soccer event feed.  When a key is present the worker
    # starts a reconnectable Sportradar Push listener and uses it as the
    # freshest sports snapshot while Polymarket remains the execution source.
    sportradar_api_key: str = ""
    sportradar_push_url: str = "https://api.sportradar.com/soccer/{access_level}/v4/stream/events/subscribe"
    sportradar_schedule_url: str = "https://api.sportradar.com/soccer/{access_level}/v4/{language}/schedules/live/schedules.json"
    sportradar_access_level: str = "trial"
    sportradar_language: str = "en"
    # KickoffAPI starts as a measured shadow source. 1.5s is the production
    # target after switching to a paid plan; the active VPS env can keep the
    # conservative free-plan budget until that purchase is complete.
    kickoff_api_key: str = ""
    kickoff_base_url: str = "https://api.kickoffapi.com/api/v1"
    kickoff_shadow_enabled: bool = True
    # After Pro wins enough measured provider races, this may promote its
    # score changes into the same event-driven hot lane as Sportradar. It is
    # deliberately off until the feed has been validated in shadow.
    kickoff_hot_lane_enabled: bool = False
    kickoff_shadow_poll_sec: float = 1.5
    kickoff_shadow_idle_poll_sec: float = 300.0
    kickoff_shadow_daily_budget: int = 80
    # Public live-score fallback for manual fixtures.  It is activated only
    # after the Polymarket kickoff gate, so scheduled matches do not consume
    # requests before they are live.  One request covers all watched games.
    sports_score_fallback_enabled: bool = True
    sports_score_fallback_url: str = "https://site.api.espn.com/apis/site/v2/sports/soccer/all/scoreboard"
    # 20ms board polls — as fast as is practical before pure rate-limit waste.
    sports_score_fallback_poll_sec: float = 0.02
    # Flashscore global soccer board — active goal trigger (same lane as ESPN).
    # One encoded feed covers all live fixtures; matched to the watchlist by
    # team names. Public ``X-Fsign`` header mirrors what the website sends.
    sports_flashscore_enabled: bool = True
    sports_flashscore_url: str = "https://global.flashscore.ninja/2/x/feed/f_1_0_2_en_1"
    sports_flashscore_fsign: str = "SW9D1eZo"
    sports_flashscore_poll_sec: float = 0.02
    # Match-specific incident feeds bypass the ~150s aggregate CDN cache.
    # Keep this fast but bounded; the feed loop caps total request rate as the
    # number of simultaneous manual fixtures grows.
    sports_flashscore_direct_poll_sec: float = 0.10
    # Push is the goal path. REST schedules only map manual fixtures and act
    # as a fallback, so keep them off the trial quota's hot path.
    # Trial quota is only suitable for initial/manual mapping. Push carries
    # goals; Polymarket WS remains the live fallback between hourly refreshes.
    sportradar_schedule_poll_sec: float = 3600.0
    # Sportradar Push is near real-time, but Gamma discovery/book snapshots
    # can add a few seconds.  Keep a bounded 45s reaction window so a goal is
    # still actionable without allowing stale, already repriced markets.
    # Keep retrying briefly when Polymarket suspends the book after a goal.
    # The initial entry remains immediate; this only bounds later retries.
    sports_goal_window_seconds: float = 90.0
    # A live goal is provisional for a short moment (offside/VAR corrections
    # can retract the score). Keep the exact books warm immediately, but wait
    # for the score to remain stable before creating a paper order.
    # The operator prefers the fastest possible goal lane: a trusted provider
    # score event is actionable immediately, without cross-provider waiting.
    sports_goal_confirmation_seconds: float = 0.0
    # After an externally confirmed goal, allow exact over-/team-total lines
    # below the normal 98c certainty threshold, but keep a hard floor so a
    # provisional/VAR-doubt book (e.g. 20c) cannot fill. Markets that have
    # not repriced toward certainty stay blocked until the ask recovers.
    sports_goal_min_ask: float = 0.70
    # Refuse near-100¢ residual asks. Certainty snipes need leftover edge after
    # fees; filling at 99–100¢ is paper theater with ~$0 upside.
    sports_goal_max_ask: float = 0.97
    sports_goal_max_order_usd: float = 25.0
    # Paper fills can wait briefly to approximate a live taker RTT. The operator
    # wants goal entries to fire as soon as the score event arrives, so default
    # to 0 and hunt the reopened ask instead of sleeping.
    sports_order_latency_ms: float = 0.0
    # Do not block the goal cycle waiting for a closed book to reopen. The
    # subscribed CLOB websocket wakes the worker immediately on the next book
    # update, while the 100 ms scheduler remains a REST fallback.
    sports_goal_ask_hunt_ms: float = 0.0
    # Soccer is operator-directed: only exact events in sports_watchlist.json
    # are discovered, subscribed and considered for certainty snipe fills.
    sports_manual_only: bool = True
    # Exact manual fixtures are cheap, but each one still adds Gamma event
    # lookups and CLOB subscriptions while live. Keep the hot set bounded.
    sports_watchlist_max: int = 12
    # Do not open the paid/external live-feed path before Polymarket's
    # scheduled start. A small positive value can be used to prewarm it.
    sports_external_start_lead_seconds: float = 0.0
    # Watched soccer is event-driven. A high/illiquid ask by itself does not
    # prove an outcome; only a confirmed score change may open exact lines
    # that the new score has already made mathematically true.
    sports_soccer_goal_only: bool = True
    state_path: Path = Path("data/paper_state.json")
    # Operator-managed soccer watchlist.  Worker resolves relative paths
    # beside state_path so the VPS writes under its allowed data directory.
    watchlist_path: Path = Path("data/sports_watchlist.json")
    # The production dashboard is reached through an SSH tunnel. Keeping the
    # API on loopback prevents accidental public exposure of control routes.
    host: str = "127.0.0.1"
    port: int = 8787
    # Compatibility with the authenticated API/static dashboard wrapper used
    # on the VPS. These settings stay independent of the trading hot path.
    dashboard_token: str = ""
    api_docs_enabled: bool = False
    frontend_dir: Path | None = None
    # Fail-closed latch for the future authenticated order path. This build
    # remains paper-only until a separate live executor is implemented.
    live_execution_enabled: bool = False
    live_max_order_usd: float = 2.5
    live_max_deploy_usd: float = 10.0
    live_max_daily_loss_usd: float = 5.0
    gamma_url: str = "https://gamma-api.polymarket.com"
    clob_url: str = "https://clob.polymarket.com"
    clob_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    # 0 disables time-based expiry while the socket is healthy. Disconnects
    # clear the cache and automatically fall back to REST.
    clob_ws_max_age_sec: float = 0.0
    http_connect_timeout_sec: float = 1.0
    http_read_timeout_sec: float = 3.0
    http_keepalive_connections: int = 40
    # Optional remote durability. DATABASE_URL is intentionally accepted
    # without the SNIPE_ prefix because managed Postgres providers normally
    # inject that conventional variable name. It is never queried from the
    # goal/execution hot path.
    database_url: str = Field(
        default="",
        validation_alias=AliasChoices("DATABASE_URL", "SNIPE_DATABASE_URL"),
    )
    database_instance_id: str = "certainty-snipe-paper"
    persistence_flush_delay_ms: float = 25.0

    @model_validator(mode="after")
    def validate_security_boundary(self) -> "Settings":
        token = self.dashboard_token.strip()
        if token and len(token) < 32:
            raise ValueError("SNIPE_DASHBOARD_TOKEN must contain at least 32 characters")
        if self.host.strip().casefold() not in {"127.0.0.1", "::1", "localhost"} and not token:
            raise ValueError("A non-loopback SNIPE_HOST requires SNIPE_DASHBOARD_TOKEN")
        if self.live_execution_enabled:
            raise ValueError(
                "Live execution is intentionally unavailable in this paper-only build"
            )
        return self


def get_settings() -> Settings:
    return Settings()
