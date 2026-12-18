from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from collections import Counter, deque
from collections.abc import Coroutine, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from html import escape
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from websockets.exceptions import ConnectionClosed, WebSocketException

from weather_trader.analysis.decision_journal import PaperDecisionJournal
from weather_trader.analysis.race_log import RaceLog, RaceMarket
from weather_trader.api.store import ReadModel
from weather_trader.config import ExecutionMode, Settings
from weather_trader.database import (
    Database,
    DisabledDiscoveryRepository,
    DisabledPaperRepository,
    DiscoveryRepository,
    PaperRepository,
)
from weather_trader.discovery.gamma import GammaClient, MarketResolution
from weather_trader.discovery.service import MarketDiscoveryService
from weather_trader.domain.models import (
    DiscoveredMarket,
    Observation,
    ResolutionSpec,
    StationMetadata,
)
from weather_trader.execution import (
    DryRunExecutionPolicy,
    DryRunExecutionRouter,
    DryRunOrderIntent,
    LiveExecutionConfig,
    LiveExecutionRouter,
    OrderSide,
    TimeInForce,
)
from weather_trader.market_data import (
    ClobMarketDataClient,
    LocalOrderBook,
    MarketWebSocketClient,
    OrderBookDesynchronizedError,
    merge_complementary_liquidity,
)
from weather_trader.notifications import TelegramNotifier
from weather_trader.paper import (
    PaperCandidate,
    PaperCheckpointStore,
    PaperClosedTrade,
    PaperOrder,
    PaperPosition,
    PaperSignal,
    PaperTradingEngine,
    SignalAuditCompactor,
    StationExtrema,
)
from weather_trader.paper.distribution import (
    BinMarket,
    DistLedger,
    DistributionLane,
    register_station_zone,
)
from weather_trader.resolution_rules import ResolutionRulesParser
from weather_trader.signals.temperature_market import (
    QuestionTemperatureRange,
    TemperatureQuestionParser,
    celsius_to_unit,
)
from weather_trader.weather import (
    AviationWeatherProvider,
    CheckWxObservationProvider,
    EnsembleExtremeForecast,
    EnsembleForecastError,
    EnsembleForecastRequest,
    NationalWeatherServiceProvider,
    OpenMeteoEnsembleProvider,
    PrimaryDailyExtrema,
    ResolutionSourceVerifier,
    SynopticObservationProvider,
    TgftpObservationProvider,
    WeatherCompanyObservationProvider,
    WeatherGovTimeseriesProvider,
    WeatherProviderError,
    WeatherUndergroundDailyProvider,
)
from weather_trader.weather.hko import HKO_STATION_ID, HkoObservationProvider
from weather_trader.weather.metar_settlement import routine_metar_temperature
from weather_trader.weather.nbm import NbmHourlyProvider
from weather_trader.weather.tgftp_cycle import TgftpCycleProvider

logger = logging.getLogger(__name__)


def _telegram_text(value: object) -> str:
    """Escape dynamic market data before sending Telegram HTML."""

    return escape(str(value), quote=False)


# Mirrors frontend/src/lib/polymarketLinks.ts exactly: Polymarket's website
# serves the *event* page, not the individual market/bucket page -- and Gamma
# returns an empty `events` array for these weather markets, so there is
# usually no event slug to read directly. Every weather market slug is
# `<event slug>-<bucket>` where the event slug always ends at the
# `-on-<month>-<day>-<year>` date, so truncating there recovers the event
# slug the website actually serves. Keep the two patterns in sync.
_WEATHER_EVENT_SLUG_RE = re.compile(
    r"^((?:highest|lowest)-temperature-in-[a-z0-9-]+-on-[a-z]+-\d{1,2}-\d{4})(?:-.+)?$"
)


def _weather_event_slug(market_slug: str) -> str | None:
    match = _WEATHER_EVENT_SLUG_RE.match((market_slug or "").strip())
    return match.group(1) if match else None


def _polymarket_event_href(market: DiscoveredMarket | None) -> str | None:
    """The Polymarket event URL for a market, or None if no slug is known."""

    if market is None:
        return None
    slug = (market.event_slug or "").strip() or _weather_event_slug(market.slug)
    if not slug:
        return None
    return f"https://polymarket.com/event/{quote(slug, safe='')}"


# Telegram rejects a message outright past 4096 UTF-16 code units -- the bot
# never sees the failure, the operator just gets silence. A dozen open
# positions in the existing rich format measured 6,755, so any list-style
# reply must paginate rather than trust a single sendMessage. The margin
# below the hard cap covers multi-unit emoji and keeps the arithmetic simple.
_TELEGRAM_MESSAGE_BUDGET = 3500

# Sentinel for memo dictionaries whose stored value can legitimately be None.
_MISSING: object = object()

# Shutdown has to be bounded by construction. systemd allows TimeoutStopSec=30
# and then SIGKILLs, which has already happened in production and takes any
# still-queued persistence batch with it. Each phase therefore gets its own
# budget and the total stays comfortably under 30s, so a single wedged
# component can no longer cost us the whole shutdown. A phase that overruns is
# logged BY NAME: the SIGKILL left no evidence at all, which is why the cause
# could previously only be guessed at.
_SHUTDOWN_TASK_TIMEOUT_SECONDS = 8.0
_SHUTDOWN_PERSISTENCE_DRAIN_SECONDS = 10.0
_SHUTDOWN_PERSISTENCE_TASK_SECONDS = 5.0
_SHUTDOWN_STREAM_TIMEOUT_SECONDS = 8.0
_SHUTDOWN_CLIENT_TIMEOUT_SECONDS = 5.0


def _paginate_telegram_blocks(
    header: list[str], blocks: list[list[str]]
) -> list[str]:
    """Group pre-rendered line blocks into messages under Telegram's limit.

    Never splits inside one block, so each position/order entry -- and its
    HTML tags -- always lands whole in a single message.
    """

    def rendered_len(rendered_lines: list[str]) -> int:
        return sum(len(line) + 1 for line in rendered_lines)

    pages: list[str] = []
    current = list(header)
    for block in blocks:
        if (
            len(current) > len(header)
            and rendered_len(current) + rendered_len(block) > _TELEGRAM_MESSAGE_BUDGET
        ):
            pages.append("\n".join(current))
            current = list(header)
        current.extend(block)
    pages.append("\n".join(current))
    return pages


def _position_exit_status(value: str) -> str:
    return {
        "waiting_for_book": "Esperando datos frescos del libro",
        "confirming_entry": "Confirmando la entrada",
        "waiting_fresh_book": "Esperando libro fresco",
        "waiting_buyer_0.99": "Esperando comprador real a 99¢",
        "waiting_full_depth_0.99": "Falta profundidad compradora a 99¢",
        "executable_0.99": "Venta ejecutable a 99¢",
        "executable_0.99_taker": "Venta ejecutable a 99¢",
        "stop_resting_at_floor": "Stop armado: venta puesta en el piso (no se malvende en el hueco)",
    }.get(value, "Salida publicada a 99¢")


def _entry_order_funnel(orders: Iterable[PaperOrder]) -> dict[str, int | float | str]:
    """Count what became of every entry order, and why the pulled ones went.

    Reported as counts plus one ratio: the fill rate is the number the whole
    passive-entry design lives or dies by, and deriving it by hand from the
    order list is exactly why it went unnoticed for so long.
    """

    resolved = 0
    filled = 0
    open_now = 0
    expired: Counter[str] = Counter()
    cancelled: Counter[str] = Counter()
    for order in orders:
        if order.purpose != "ENTRY" or order.side != "BUY":
            continue
        if order.status in {"OPEN", "PARTIAL"}:
            open_now += 1
            continue
        resolved += 1
        if order.status == "FILLED":
            filled += 1
        elif order.status == "EXPIRED":
            expired[order.cancel_reason or order.expiry_reason] += 1
        elif order.status == "CANCELLED":
            cancelled[order.cancel_reason or "unknown"] += 1
    return {
        "paper_entry_orders_open": open_now,
        "paper_entry_orders_resolved": resolved,
        "paper_entry_orders_filled": filled,
        "paper_entry_order_fill_rate": (filled / resolved) if resolved else 0.0,
        "paper_entry_orders_expired": sum(expired.values()),
        "paper_entry_orders_cancelled": sum(cancelled.values()),
        "paper_entry_order_expiry_reasons": ",".join(
            f"{reason}:{count}" for reason, count in expired.most_common(6)
        ),
        "paper_entry_order_cancel_reasons": ",".join(
            f"{reason}:{count}" for reason, count in cancelled.most_common(6)
        ),
    }


def _signed_money(value: Decimal) -> str:
    """Format money with the sign before the currency, not after it.

    Naively prefixing a sign to `${value}` renders a loss as `$-5.00`.
    """

    return f"{'+' if value >= 0 else '-'}${abs(value):.2f}"


def _diag_seconds(value: float | None) -> str:
    """Render a lag/delay that can span seconds to hours, or be absent.

    Sub-minute values keep a decimal: these are latency numbers where 2.4s and
    3.4s are a meaningful difference that whole seconds would erase.
    """

    if value is None:
        return "—"
    return f"{value:.1f}s" if value < 60 else _short_duration(value)


def _rejection_reason_text(reason: str) -> str:
    """Translate the most common gate codes; unknown ones pass through raw.

    Falling back to the code rather than to a vague label keeps a new gate
    diagnosable the day it ships, instead of silently reading as "otro".
    """

    return {
        "monotonic_confirmation_required": "falta confirmación monotónica",
        "intraday_probability_not_monotonic_confirmation": "probabilidad intradía, no sello",
        "high_confidence_confirmation_required": "falta confirmación de alta confianza",
        "rapid_exit_book_not_ready": "libro de salida rápida no listo",
        "rapid_exit_flow_too_slow": "flujo comprador demasiado lento",
        "rapid_exit_structural_confirmation_missing": "estructura de salida sin confirmar",
        "net_edge_below_threshold": "margen neto bajo el umbral",
        "non_positive_expected_value": "valor esperado no positivo",
        "entry_has_no_net_round_trip_profit": "sin ganancia neta ida y vuelta",
        "spread_too_wide": "spread demasiado ancho",
        "entry_book_stale": "libro de entrada rancio",
        "orderbook_desynchronized": "libro desincronizado",
        "primary_source_confirmation_unavailable": "fuente contractual no disponible",
        "resolution_confidence_too_low": "confianza de resolución baja",
        "station_disagreement": "desacuerdo entre estaciones",
        "hourly_only_market_requires_contractual_seal": "mercado horario exige sello contractual",
        "strict_price_requires_probability_0.999": "precio >98¢ exige probabilidad 0.999",
        "monotonic_entry_contradicts_market_consensus": "contradice el consenso del mercado",
        "ensemble_local_entry_window_not_open": "ventana horaria local aún cerrada",
        "ensemble_probability_below_threshold": "probabilidad del ensemble bajo el umbral",
        "model_probability_below_threshold": "probabilidad del modelo bajo el umbral",
        "extreme_not_yet_passed": "pronóstico: el extremo del día aún no ha pasado (esperando que el termómetro dé la vuelta)",
        "forecast_center_too_close_to_bin": "el pronóstico cae en ese rango o a menos de 2° de él",
        "ensemble_off_track_vs_observations": "el pronóstico ya fue desmentido por las lecturas de hoy",
        "recent_history_contradicts_forecast": "la estación ya cayó en ese rango esta semana; sólo con sello",
        "maker_bid_too_far_behind_best_bid": "libro ya decidido: nuestra puja quedaría muy detrás de la mejor",
        "ensemble_forecast_stale": "pronóstico del ensemble rancio",
        "ensemble_forecast_unavailable": "pronóstico del ensemble no disponible",
        "ensemble_bias_capped": "sesgo del ensemble limitado",
        "ensemble_sanity_veto_uncorroborated_reading": "lectura única vetada por el ensemble",
        "fast_exit_path_not_ready": "ruta de salida rápida no lista",
        "fast_exit_liquidity_insufficient": "liquidez insuficiente para salir",
        "thin_exit_queue_without_real_buy_flow": "cola de salida fina sin flujo comprador",
        "primary_source_confirmation_stale": "confirmación contractual rancia",
        "primary_secondary_temperature_disagreement": "desacuerdo de temperatura entre fuentes",
        "first_mover_primary_awaiting_corroboration": "esperando corroboración (contractual)",
        "first_mover_single_source_awaiting_corroboration": "esperando corroboración (una fuente)",
        "market_station_mismatch": "estación no coincide con el mercado",
        "station_quarantined_pending_calibration": "estación en cuarentena",
        "target_date_not_today": "la fecha del mercado no es hoy",
        "value_entry_requires_monotonic_confirmation": "entrada de valor exige sello monotónico",
        "entry_price_below_reference_style_floor": "precio bajo el piso de referencia",
    }.get(reason.strip(), reason.strip())


def _position_is_sealed(position: PaperPosition) -> bool:
    """Whether the entry rests on a physical fact rather than a forecast.

    A sealed position's outcome is already recorded and irreversible, so a
    falling bid is exit-speed risk. An unsealed one can still be wrong, which
    is the distinction that decides how worried to be about the same red number.
    """

    return position.first_mover_tier != "none" or bool(position.confirming_sources)


def _bot_win_probability_line(
    model_probability: Decimal, *, sealed: bool
) -> str:
    """The bot's own estimate that this bet wins, as a plain percentage.

    This is the probability the entry decision itself was made on -- the
    ensemble/observation estimate after calibration -- not the market price
    (that is the line above it). It is capped by the engine at 99.95%, and a
    forecast-only entry is still a forecast, which the tag says out loud so a
    97% never reads as a promise.
    """

    pct = min(Decimal("99.9"), max(Decimal(0), model_probability * 100))
    basis = "sellada por observación" if sealed else "pronóstico, aún puede fallar"
    return f"🤖 <b>Prob. de ganar según el bot</b>  {pct:.1f}%  ({basis})"


def _position_fair_pnl(position: PaperPosition) -> tuple[Decimal, bool]:
    """Open P&L at the market's real opinion, and whether the book is an
    air pocket.

    The engine marks to the best bid: what a forced sale would fetch right
    now. On these thin books the only bid is often a bargain-hunter at 0.50
    while sellers still ask 0.96 (Miami 2026-09-14, "-$12" on a bet the
    sellers valued at 0.96) -- an air pocket, not a repricing. The headline
    uses the bid/ask midpoint when both sides exist; the forced-sale figure
    stays available as `unrealized_pnl`.
    """

    bid, ask = position.best_bid, position.best_ask
    if bid is not None and ask is not None:
        mark = (bid + ask) / 2
        air_pocket = ask - bid >= Decimal("0.15")
    else:
        mark = bid if bid is not None else (ask if ask is not None else position.mark_price)
        air_pocket = False
    return position.shares * mark - position.cost_basis, air_pocket


def _position_market_probability_line(position: PaperPosition) -> str:
    """The market's own current price for this exact bet, reframed as a
    probability -- the number that otherwise has to be looked up by hand on
    Polymarket every time.

    `best_bid` is what a real seller could get RIGHT NOW by crossing the
    book -- not something the bot computes, the same executable price
    Polymarket's own displayed odds come from. Compared against the price
    paid at entry so a reader sees whether the bet has moved for or against
    them, independent of whether the exit order resting at 0.99 has found a
    buyer yet (a separate question -- see the order-book line below).
    """

    entry_pct = position.average_entry * 100
    if position.best_bid is None:
        return (
            f"🎯 <b>Probabilidad de mercado</b>  entró en {entry_pct:.0f}%"
            "  ·  sin cotización real ahora"
        )
    now_pct = position.best_bid * 100
    if position.best_bid > position.average_entry:
        arrow = "🔺"
    elif position.best_bid < position.average_entry:
        arrow = "🔻"
    else:
        arrow = "➖"
    return (
        f"🎯 <b>Probabilidad de mercado</b>  {now_pct:.0f}% ahora {arrow}"
        f"  (entró en {entry_pct:.0f}%)"
    )


def _position_risk_line(position: PaperPosition, now: datetime) -> str:
    """One line naming what actually protects (or threatens) the position."""

    if position.stop_loss_since is not None:
        held = _short_duration((now - position.stop_loss_since).total_seconds())
        return f"⚠️ <b>Stop-loss contando</b> desde hace {held}"
    if _position_is_sealed(position):
        tier = {
            "contractual": "fuente contractual",
            "two_source": "dos fuentes",
            "single_source": "una fuente",
        }.get(position.first_mover_tier, position.first_mover_tier)
        sources = ", ".join(position.confirming_sources[:3])
        detail = f" · {_telegram_text(sources)}" if sources else ""
        return f"🔒 <b>Sellada</b> ({_telegram_text(tier)}){detail}"
    return "🔮 <b>Sin sellar</b> · entrada por pronóstico, stop-loss activo"


def _short_duration(seconds: float) -> str:
    """Return a compact duration that stays readable at every scale."""

    seconds = max(0, round(float(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600:02d}h"


def _paper_trade_reason(value: object) -> str:
    """Translate internal close codes into an operator-friendly explanation."""

    reason = str(value).strip()
    if reason in {"full_exit_0.99", "full_exit_0.99_taker"}:
        return "Venta completa ejecutada al encontrar comprador real a 99¢."
    if reason == "full_gtc_exit_0.99":
        return "La orden de salida completa publicada a 99¢ fue llenada por el mercado."
    if reason in {"resolved", "resolution"}:
        return "Mercado resuelto; la posición se cerró al liquidarse el resultado."
    if reason == "market_resolution_win":
        return "Gamma confirmó el resultado ganador y el mercado se liquidó a $1."
    if reason == "market_resolution_loss":
        return "Gamma confirmó el resultado perdedor y el mercado se liquidó a $0."
    if reason.startswith("full_exit_"):
        price = reason.removeprefix("full_exit_").replace("_", " ")
        return f"Venta completa ejecutada al precio objetivo de {price}."
    if not reason:
        return "Cierre registrado por el motor de paper trading."
    return reason.replace("_", " ").capitalize() + "."


@dataclass(frozen=True)
class _PaperPersistenceBatch:
    state: dict[str, object] | None
    signals: tuple[dict[str, object], ...]
    orders: tuple[dict[str, object], ...]
    positions: tuple[dict[str, object], ...]
    fills: tuple[dict[str, object], ...]
    # `state` drives TWO sinks with very different needs: the local checkpoint
    # file (the primary crash-recovery source, must track every portfolio
    # change) and the 2.78MB audit-database mirror (a fallback, only read when
    # the local file is gone). Gating `state` itself to throttle the database
    # silently throttled the local file too, which would have lost up to a
    # minute of fills on any restart -- so the throttle lives here instead.
    mirror_state_to_db: bool = False


def _closed_trade_route_counts(trades: Sequence[PaperClosedTrade]) -> dict[str, object]:
    """Break the closed-trade record down by the path that authorized entry.

    A first-mover tier of ``none`` means the trade entered through the ordinary
    confirmed route rather than by being early, so the split answers whether the
    bot earns from speed or from patience - the two demand different tuning.
    """

    tiers = Counter(trade.first_mover_tier for trade in trades)
    sources = Counter(
        source for trade in trades for source in trade.confirming_sources
    )
    profitable = [trade for trade in trades if trade.pnl > 0]
    return {
        "paper_closed_trade_count": len(trades),
        "paper_closed_trade_win_count": len(profitable),
        "paper_closed_by_first_mover_tier": ",".join(
            f"{tier}:{count}" for tier, count in sorted(tiers.items())
        ),
        "paper_closed_by_confirming_source": ",".join(
            f"{source}:{count}" for source, count in sources.most_common()
        ),
        "paper_closed_median_hold_seconds": _median(
            [float(trade.hold_seconds) for trade in trades]
        ),
    }


def _median(samples: list[float]) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[middle], 3)
    return round((ordered[middle - 1] + ordered[middle]) / 2, 3)


def _average(samples: list[float]) -> float | None:
    return round(sum(samples) / len(samples), 3) if samples else None


class DiscoveryRuntime:
    """Keeps the read model and PostgreSQL audit store synchronized with Gamma."""

    # Defaults for state added after many tests began building the runtime with
    # ``__new__``; real instances overwrite them in ``__init__``.
    _hko: HkoObservationProvider | None = None
    _nbm: NbmHourlyProvider | None = None
    _tgftp_cycle: TgftpCycleProvider | None = None
    _race_log: RaceLog | None = None
    _paper_hko_refresh_error: str | None = None
    _paper_hko_last_refresh_at: datetime | None = None
    _publish_minutes_seeded = False
    _paper_hot_weather_window_station_count = 0

    @property
    def _publish_minutes(self) -> dict[str, deque[float]]:
        return self.__dict__.setdefault("_publish_minutes_store", {})

    def __init__(self, settings: Settings, read_model: ReadModel) -> None:
        package_root = Path(__file__).resolve().parent
        code = hashlib.sha256()
        for module in sorted(package_root.rglob("*.py")):
            code.update(module.relative_to(package_root).as_posix().encode())
            code.update(module.read_bytes())
        self._code_revision = code.hexdigest()[:16]
        # Allowlist only configuration that explains entry and simulation behavior.
        self._paper_profile = {
            "starting_bankroll": str(settings.paper_bankroll),
            "base_deploy_limit": str(settings.paper_deploy_limit),
            "daily_loss_fraction": str(settings.paper_daily_loss_fraction),
            "forecast_enabled": settings.paper_forecast_ensemble_enabled,
            "probabilistic_entry_enabled": settings.paper_probabilistic_entry_enabled,
            "monotonic_confirmation_required": settings.paper_require_monotonic_confirmation,
            "contractual_seal_required": settings.paper_require_contractual_seal,
            "engine_entries_enabled": settings.paper_engine_entries_enabled,
            "distribution_enabled": settings.distribution_enabled,
            "forecast_base_order_notional": str(settings.paper_probabilistic_entry_max_order_notional),
            "forecast_min_probability": str(settings.paper_probabilistic_entry_min_probability),
            "forecast_min_net_edge": str(settings.paper_probabilistic_entry_min_net_edge),
            "forecast_min_ask_price": str(settings.paper_probabilistic_entry_min_ask_price),
            "taker_simulation_latency_ms": settings.paper_taker_simulation_latency_ms,
            "station_day_loss_fraction": str(settings.paper_station_day_loss_fraction),
        }
        profile = hashlib.sha256(json.dumps(self._paper_profile, sort_keys=True).encode())
        self._paper_profile_revision = profile.hexdigest()[:12]
        self._paper_journal = (
            PaperDecisionJournal(
                Path(settings.paper_decision_journal_path),
                rejected_retention=timedelta(
                    hours=settings.paper_decision_journal_rejected_retention_hours
                ),
            )
            if settings.paper_decision_journal_path else None
        )
        self._paper_journal_error: str | None = None
        self._settings = settings
        self._read_model = read_model
        self._database = Database(settings.database_url)
        self._repository: DiscoveryRepository | DisabledDiscoveryRepository
        self._paper_repository: PaperRepository | DisabledPaperRepository
        if settings.database_enabled:
            self._repository = DiscoveryRepository(self._database.sessions)
            self._paper_repository = PaperRepository(self._database.sessions)
        else:
            # No database server: the engine never connects (the SQLAlchemy
            # engine is lazy), and a missing audit mirror is not an outage.
            self._repository = DisabledDiscoveryRepository()
            self._paper_repository = DisabledPaperRepository()
        self._client = GammaClient(
            str(settings.gamma_base_url),
            settings.http_timeout_seconds,
            tag_slug=settings.gamma_tag_slug,
        )
        self._service = MarketDiscoveryService(
            ResolutionRulesParser(settings.allowed_resolution_hosts)
        )
        self._clob = ClobMarketDataClient(
            str(settings.clob_base_url), settings.http_timeout_seconds
        )
        self._market_stream = MarketWebSocketClient()
        self._market_streams: list[MarketWebSocketClient] = [self._market_stream]
        self._market_stream_stop: asyncio.Event | None = None
        self._market_stream_task: asyncio.Task[None] | None = None
        self._market_stream_stops: list[asyncio.Event] = []
        self._market_stream_tasks: list[asyncio.Task[None]] = []
        self._market_stream_token_shards: tuple[tuple[str, ...], ...] = ()
        self._market_stream_tokens: tuple[str, ...] = ()
        self._weather = AviationWeatherProvider()
        self._primary_weather = WeatherUndergroundDailyProvider(
            timeout_seconds=settings.http_timeout_seconds
        )
        checkwx_api_key = (
            settings.checkwx_api_key.get_secret_value()
            if settings.checkwx_api_key is not None
            else None
        )
        # tgftp measured ahead of both AWC and CheckWX on the same reports and
        # is unmetered, so it owns the fast lane unless explicitly disabled.
        # CheckWX stays as the fallback for deployments without it.
        if settings.tgftp_enabled:
            self._fast_weather: (
                TgftpObservationProvider | CheckWxObservationProvider | None
            ) = TgftpObservationProvider(
                base_url=str(settings.tgftp_base_url),
                station_limit=settings.tgftp_station_count,
            )
        elif checkwx_api_key:
            self._fast_weather = CheckWxObservationProvider(
                checkwx_api_key,
                base_url=str(settings.checkwx_base_url),
                station_limit=settings.paper_fast_weather_station_count,
                daily_request_budget=settings.checkwx_daily_request_budget,
            )
        else:
            self._fast_weather = None
        twc_api_key = (
            settings.twc_api_key.get_secret_value()
            if settings.twc_api_key is not None
            else None
        )
        self._twc_weather = (
            WeatherCompanyObservationProvider(
                twc_api_key,
                base_url=str(settings.twc_base_url),
            )
            if settings.twc_enabled and twc_api_key
            else None
        )
        synoptic_token = (
            settings.synoptic_token.get_secret_value()
            if settings.synoptic_token is not None
            else None
        )
        self._synoptic_weather = (
            SynopticObservationProvider(
                synoptic_token,
                base_url=str(settings.synoptic_base_url),
            )
            if settings.synoptic_enabled and synoptic_token
            else None
        )
        # A separate instance from self._fast_weather: that one is exclusive
        # with tgftp and races for speed, this one only ever runs alongside
        # it as a slower, independent corroboration read -- the two must not
        # share request-count/budget bookkeeping.
        self._checkwx_corroboration = (
            CheckWxObservationProvider(
                checkwx_api_key,
                base_url=str(settings.checkwx_base_url),
                station_limit=settings.paper_fast_weather_station_count,
                daily_request_budget=settings.checkwx_daily_request_budget,
            )
            if settings.checkwx_corroboration_enabled and checkwx_api_key
            else None
        )
        self._nws_weather = (
            NationalWeatherServiceProvider(
                httpx.AsyncClient(
                    base_url=settings.nws_base_url,
                    headers={"User-Agent": "weather-trader/0.1 (+operations)"},
                    timeout=settings.http_timeout_seconds,
                )
            )
            if settings.nws_enabled
            else None
        )
        self._source_verifier = ResolutionSourceVerifier(
            settings.allowed_resolution_hosts,
            httpx.AsyncClient(
                timeout=settings.http_timeout_seconds, follow_redirects=False
            ),
        )
        self._verified_sources: dict[str, tuple[bool, datetime]] = {}
        self._paper_verified_source_count = 0
        self._paper_unverified_source_count = 0
        self._nws_extrema_cache: dict[tuple[str, date], StationExtrema] = {}
        self._paper_nws_refresh_error: str | None = None
        self._paper_nws_station_count = 0
        self._paper_nws_last_refresh_at: datetime | None = None
        # Same contractual role as _nws_weather, for the non-US ("K") stations
        # api.weather.gov cannot serve. Kept in its own cache because the NWS
        # cache is pruned against the K-only key set.
        use_synoptic_account_for_intl_timeseries = bool(
            settings.weather_gov_timeseries_use_synoptic_account and synoptic_token
        )
        self._weather_gov_timeseries = (
            WeatherGovTimeseriesProvider(
                api_key=synoptic_token if use_synoptic_account_for_intl_timeseries else None,
                token=(
                    None
                    if use_synoptic_account_for_intl_timeseries
                    else settings.weather_gov_timeseries_token
                ),
                base_url=str(settings.weather_gov_timeseries_base_url),
                timeout_seconds=settings.http_timeout_seconds,
            )
            if settings.weather_gov_timeseries_enabled
            and (
                use_synoptic_account_for_intl_timeseries
                or settings.weather_gov_timeseries_token.strip()
            )
            else None
        )
        self._intl_timeseries_extrema_cache: dict[tuple[str, date], StationExtrema] = {}
        self._paper_intl_timeseries_refresh_error: str | None = None
        self._paper_intl_timeseries_station_count = 0
        self._paper_intl_timeseries_priority_station_count = 0
        self._paper_intl_timeseries_last_refresh_at: datetime | None = None
        self._intl_timeseries_full_refreshed_at: datetime | None = None
        self._hko = HkoObservationProvider() if settings.hko_enabled else None
        self._paper_hko_refresh_error: str | None = None
        self._paper_hko_last_refresh_at: datetime | None = None
        self._nbm = (
            NbmHourlyProvider(
                base_url=settings.nbm_base_url,
                max_bias_celsius=settings.paper_forecast_max_bias_celsius,
                sigma_floor_fahrenheit=settings.nbm_sigma_floor_fahrenheit,
                max_cycle_age=timedelta(seconds=settings.nbm_max_cycle_age_seconds),
            )
            if settings.nbm_enabled
            else None
        )
        # NBM fallback forecasts for stations' running day; consulted only
        # when Open-Meteo has none for the same (station, day).
        self._nbm_forecast_cache: dict[tuple[str, date], EnsembleExtremeForecast] = {}
        self._nbm_checked_at: datetime | None = None
        self._tgftp_cycle = (
            TgftpCycleProvider(base_url=settings.tgftp_base_url)
            if settings.tgftp_cycle_enabled
            else None
        )
        self._paper_tgftp_cycle_error: str | None = None
        self._race_log = (
            RaceLog(
                Path(settings.paper_race_log_path),
                correction_buffer=settings.paper_monotonic_correction_buffer,
                max_book_age_seconds=settings.paper_entry_book_max_age_seconds,
            )
            if settings.paper_race_log_path
            else None
        )
        self._paper_tgftp_cycle_rows = 0
        self._paper_tgftp_cycle_last_poll_at: datetime | None = None
        self._paper_nbm_refresh_error: str | None = None
        self._paper_nbm_last_rebuild_at: datetime | None = None
        open_meteo_api_key = (
            settings.open_meteo_api_key.get_secret_value()
            if settings.open_meteo_api_key is not None
            else None
        )
        self._forecast = OpenMeteoEnsembleProvider(
            max_bias_celsius=settings.paper_forecast_max_bias_celsius,
            base_url=str(settings.open_meteo_ensemble_base_url),
            api_key=open_meteo_api_key,
            models=settings.open_meteo_ensemble_models,
            daily_weighted_call_budget=(settings.open_meteo_daily_weighted_call_budget),
        )
        self._question_parser = TemperatureQuestionParser()
        self._paper = PaperTradingEngine(settings)
        self._dry_run_execution = DryRunExecutionRouter(
            DryRunExecutionPolicy(
                max_book_age_seconds=min(
                    settings.paper_entry_book_max_age_seconds,
                    settings.paper_exit_book_max_age_seconds,
                ),
                max_order_notional=settings.paper_max_order_notional,
                final_exit_price=settings.paper_exit_final,
            )
        )
        self._live_execution = LiveExecutionRouter(
            LiveExecutionConfig(
                enabled=settings.live_execution_enabled,
                manual_approval=settings.live_manual_approval,
                private_key=(
                    settings.live_private_key.get_secret_value()
                    if settings.live_private_key is not None
                    else None
                ),
                api_key=(
                    settings.live_api_key.get_secret_value()
                    if settings.live_api_key is not None
                    else None
                ),
                api_secret=(
                    settings.live_api_secret.get_secret_value()
                    if settings.live_api_secret is not None
                    else None
                ),
                api_passphrase=(
                    settings.live_api_passphrase.get_secret_value()
                    if settings.live_api_passphrase is not None
                    else None
                ),
                funder=settings.live_funder_address,
                signature_type=settings.live_signature_type,
                max_total_notional=settings.live_max_total_notional,
                max_order_notional=settings.live_max_order_notional,
                final_exit_price=settings.paper_exit_final,
            )
        )
        self._telegram = TelegramNotifier(
            enabled=settings.telegram_enabled,
            bot_token=(
                settings.telegram_bot_token.get_secret_value()
                if settings.telegram_bot_token is not None
                else None
            ),
            chat_id=settings.telegram_chat_id,
            api_base_url=settings.telegram_api_base_url,
            timeout_seconds=settings.telegram_timeout_seconds,
            poll_seconds=settings.telegram_poll_seconds,
            command_handler=self._handle_telegram_command,
        )
        self._telegram_notified_entry_ids: set[str] = set()
        self._telegram_notified_trade_ids: set[str] = set()
        self._dry_run_mirrored_entry_ids: set[str] = set()
        self._dry_run_mirrored_trade_ids: set[str] = set()
        self._telegram_summary_dates: set[date] = set()
        self._weather_cache: dict[tuple[str, datetime], Observation] = {}
        # `_extrema` is called once per live market each cycle (~1k calls) but
        # only ever resolves ~50 distinct (station, timezone, date) triples, and
        # each call used to linearly scan the whole 54h observation cache with a
        # per-row timezone conversion. Bump `_weather_cache_revision` on every
        # mutation of `_weather_cache`; the station index and the extrema memo
        # below are both rebuilt lazily only when that revision moves, so a run
        # of cycles between weather refreshes reuses the work.
        self._weather_cache_revision = 0
        self._weather_cache_by_station: dict[str, list[Observation]] = {}
        self._weather_cache_index_revision = -1
        self._extrema_memo: dict[tuple[str, str, date, bool, bool], StationExtrema | None] = {}
        self._extrema_memo_revision = -1
        # TWC Currents On Demand is blended data. Keep it outside the execution
        # extrema cache so it can accelerate WU refreshes without silently
        # becoming contractual evidence.
        self._twc_weather_cache: dict[str, Observation] = {}
        self._primary_extrema_cache: dict[tuple[str, date], StationExtrema] = {}
        # Stopwatches for the contractual confirmation path, which measured ~14
        # minutes behind the observation and is what actually gates entry.
        # Separating them tells apart a late trigger, a slow fetch, and a
        # contractual page that is simply published behind - only the first two
        # are ours to fix.
        self._primary_source_marked_at: dict[str, datetime] = {}
        self._primary_source_trigger_delays: list[float] = []
        self._primary_source_fetch_ms: list[float] = []
        self._primary_source_page_lags: list[float] = []
        # Station -> last poll that returned any report for it. Bounded by the
        # station count, so it needs no pruning.
        self._weather_confirmed_at: dict[tuple[str, str], datetime] = {}
        self._primary_source_full_refreshed_at: datetime | None = None
        self._primary_source_last_station_refresh: dict[str, datetime] = {}
        self._primary_source_retry_until: dict[str, datetime] = {}
        self._weather_refreshed_at: datetime | None = None
        self._hot_weather_refreshed_at: datetime | None = None
        # Station -> minutes-of-hour at which its recent new reports reached us.
        self._publish_minutes_seeded = False
        self._paper_hot_weather_window_station_count = 0
        self._fast_weather_refreshed_at: datetime | None = None
        self._twc_weather_refreshed_at: datetime | None = None
        self._forecast_cache: dict[tuple[str, date], EnsembleExtremeForecast] = {}
        self._forecast_refreshed_at: datetime | None = None
        # Weighted calls the last full ensemble refresh charged; paces the
        # scheduled refresh so the free daily quota lasts to the UTC reset.
        self._forecast_full_refresh_cost = 0
        self._forecast_attempted_station_ids: set[tuple[str, date]] = set()
        self._station_metadata_cache: dict[str, StationMetadata] = {}
        self._book_cache: dict[str, LocalOrderBook] = {}
        self._book_reconciled_at: datetime | None = None
        self._refresh_lock = asyncio.Lock()
        self._paper_lock = asyncio.Lock()
        self._paper_data_lock = asyncio.Lock()
        # A newly published station observation can invalidate several
        # temperature strikes at once. Wake the paper cycle immediately rather
        # than waiting for the periodic safety scan.
        self._paper_cycle_wakeup = asyncio.Event()
        self._paper_hot_weather_wakeup = asyncio.Event()
        self._paper_promoted_station_until: dict[str, datetime] = {}
        self._paper_actionable_station_promotions = 0
        self._paper_checkpoint = PaperCheckpointStore(
            settings.paper_checkpoint_path, backup_interval_seconds=300
        )
        self._paper_checkpoint_lock = asyncio.Lock()
        self._paper_restore_error: str | None = None
        self._paper_checkpoint_error: str | None = None
        self._paper_last_local_checkpoint_at: datetime | None = None
        self._paper_local_checkpoint_retry_at: datetime | None = None
        self._distribution: DistributionLane | None = (
            DistributionLane(
                budget=settings.distribution_budget,
                event_budget=settings.distribution_event_budget,
                max_position_notional=settings.distribution_max_position_notional,
                min_notional=settings.distribution_min_notional,
                max_bins_per_event=settings.distribution_max_bins_per_event,
                min_probability=settings.distribution_min_probability,
                max_entry_price=settings.distribution_max_entry_price,
                min_expected_return=settings.distribution_min_expected_return,
                take_profit_bid=settings.distribution_take_profit_bid,
                overpriced_margin=settings.distribution_overpriced_margin,
                cut_probability=settings.distribution_cut_probability,
                max_events_per_cycle=settings.distribution_max_events_per_cycle,
                max_open_fraction=settings.distribution_max_open_fraction,
                max_expected_return=settings.distribution_max_expected_return,
                books=self._clob.books,
                notify=self._telegram.notify,
            )
            if settings.distribution_enabled
            else None
        )
        self._distribution_store = (
            PaperCheckpointStore(settings.distribution_checkpoint_path)
            if settings.distribution_checkpoint_path
            else None
        )
        # Observation history survives restarts through its own snapshot file
        # (see `weather_cache_checkpoint_path`); it is far bigger than the
        # portfolio aggregate and changes every few seconds, so it must not
        # ride along in the per-batch paper checkpoint above.
        self._weather_cache_store = (
            PaperCheckpointStore(settings.weather_cache_checkpoint_path)
            if settings.weather_cache_checkpoint_path
            else None
        )
        self._weather_cache_saved_revision = -1
        # station -> ((local_date, max_c, min_c), ...) newest first, completed
        # days only; rebuilt hourly by `_refresh_recent_history`.
        self._recent_extremes_cache: dict[str, tuple[tuple[date, Decimal, Decimal], ...]] = {}
        self._recent_history_refreshed_at: datetime | None = None
        self._recent_history_refresh_error: str | None = None
        self._weather_cache_restored_count = 0
        self._weather_cache_last_saved_at: datetime | None = None
        self._paper_persistence_queue: asyncio.Queue[_PaperPersistenceBatch] = asyncio.Queue(
            maxsize=settings.paper_persistence_queue_max_batches
        )
        self._paper_persistence_dropped_batches = 0
        self._paper_persistence_task: asyncio.Task[None] | None = None
        # What the audit database already holds, as `table:id -> payload
        # fingerprint`. The paper engine never drops an order from memory, so
        # without this every batch re-upserted all ~8k of them: `recorded_at`
        # was refreshed to now() on every write, which (a) made
        # `prune_paper_history`'s `recorded_at < before` match nothing, so the
        # retention window could never actually delete an order -- measured
        # 2026-09-06: 8,330 order rows sharing ONE distinct timestamp, 95MB
        # and growing regardless of the configured retention -- and (b) cost a
        # full rewrite of every order on every batch, which is what made a
        # round trip ~1.5s and let the queue overflow into dropped batches.
        # Populated only after a save actually succeeds, so a failed write is
        # retried in full rather than silently skipped.
        self._persisted_audit_fingerprints: dict[str, int] = {}
        self._paper_state_db_backup_at: datetime | None = None
        self._read_model_synced_at: float | None = None
        self._signal_audit = SignalAuditCompactor(
            timedelta(seconds=settings.paper_signal_audit_heartbeat_seconds)
        )
        self._paper_persistence_error: str | None = None
        self._paper_last_persisted_at: datetime | None = None
        self._paper_last_persistence_ms: float | None = None
        self._paper_last_persisted_signals = 0
        self._paper_signal_events_pruned_at: datetime | None = None
        self._paper_last_cycle_ms: float | None = None
        self._paper_last_reaction_latency_ms: float | None = None
        self._paper_last_market_update_at: datetime | None = None
        self._paper_market_update_count = 0
        # Entry kill switch. No Telegram command sets this today (removed
        # 2026-09-04); kept as the gate `cycle`/`market_update` already check,
        # deliberately in-memory only -- a pause silently surviving a restart
        # would be far more dangerous than one that does not.
        self._paper_entries_paused = False
        self._paper_entries_paused_at: datetime | None = None
        self._paper_weather_refresh_error: str | None = None
        self._paper_hot_weather_refresh_error: str | None = None
        self._paper_hot_weather_station_count = 0
        self._paper_fast_weather_refresh_error: str | None = None
        self._paper_primary_source_refresh_error: str | None = None
        self._paper_primary_source_last_success_at: datetime | None = None
        self._paper_primary_source_station_count = 0
        self._paper_primary_source_disagreement_count = 0
        self._paper_fast_weather_station_count = 0
        self._paper_fast_weather_effective_interval_seconds: float | None = None
        self._paper_twc_weather_refresh_error: str | None = None
        self._paper_twc_weather_station_count = 0
        self._paper_twc_weather_effective_interval_seconds: float | None = None
        self._paper_synoptic_refresh_error: str | None = None
        self._paper_synoptic_station_count = 0
        self._paper_synoptic_covered_station_count = 0
        self._paper_checkwx_corroboration_refresh_error: str | None = None
        self._paper_checkwx_corroboration_station_count = 0
        self._paper_checkwx_corroboration_covered_station_count = 0
        self._paper_checkwx_corroboration_effective_interval_seconds: float | None = None
        self._paper_checkwx_corroboration_priority_station_count = 0
        self._checkwx_corroboration_refreshed_at: datetime | None = None
        self._checkwx_corroboration_full_refreshed_at: datetime | None = None
        self._paper_forecast_refresh_error: str | None = None
        self._paper_forecast_refresh_ms: float | None = None
        self._paper_resolution_last_checked_at: datetime | None = None
        self._paper_resolution_error: str | None = None
        self._paper_resolution_checked_count = 0
        self._paper_resolution_settled_wins = 0
        self._paper_resolution_settled_losses = 0
        self._paper_resolution_closed_unresolved_count = 0
        self._paper_discovered_market_count = 0
        self._paper_prepared_market_count = 0
        self._paper_candidate_count = 0
        self._paper_station_count = 0
        self._paper_weather_station_count = 0
        self._paper_forecast_station_count = 0
        self._paper_candidates: dict[str, PaperCandidate] = {}
        self._paper_outcome_pairs: dict[str, tuple[str, str]] = {}
        self._paper_hot_stream_tokens: tuple[str, ...] = ()
        self._paper_entry_inputs_revision = 0
        self._paper_last_full_entry_revision = -1
        self._paper_force_full_entry_sweep = True
        self._paper_pending_entry_station_ids: set[str] = set()
        self._paper_stream_was_entry_ready = False
        self._paper_full_entry_sweep_count = 0
        self._paper_targeted_entry_sweep_count = 0
        self._paper_targeted_entry_candidate_count = 0
        self._paper_maintenance_sweep_count = 0
        self._paper_weather_bootstrap_station_count = 0
        self._paper_weather_incremental_station_count = 0
        self._tasks: list[asyncio.Task[None]] = []
        self.last_success_at: datetime | None = None
        self.last_error: str | None = None

    async def start(self) -> None:
        if self._tasks:
            return
        if self._settings.execution_mode is ExecutionMode.PAPER:
            await self._restore_paper()
            await self._restore_weather_cache(datetime.now(UTC))
            self._telegram_notified_entry_ids = {
                f"entry-{order.order_id}"
                for order in self._paper.orders.values()
                if order.original_shares > order.remaining_shares
            }
            self._telegram_notified_trade_ids = {
                trade.trade_id for trade in self._paper.closed_trades
            }
            # Dry-run metrics describe intents observed during this process,
            # not historical records restored from PostgreSQL.
            self._dry_run_mirrored_entry_ids = set(self._telegram_notified_entry_ids)
            self._dry_run_mirrored_trade_ids = set(self._telegram_notified_trade_ids)
            self._sync_paper_read_model()
            self._paper_persistence_task = asyncio.create_task(
                self._run_paper_persistence(),
                name="weather-paper-persistence",
            )
        self._tasks.append(asyncio.create_task(self._run(), name="weather-market-discovery"))
        if self._settings.execution_mode is ExecutionMode.PAPER:
            self._tasks.append(
                asyncio.create_task(self._run_paper_data(), name="weather-paper-data-preloader")
            )
            self._tasks.append(
                asyncio.create_task(
                    self._run_hot_weather(),
                    name="weather-priority-metar",
                )
            )
            if self._twc_weather is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_twc_weather(),
                        name="weather-twc-comparison",
                    )
                )
            self._tasks.append(
                asyncio.create_task(
                    self._run_recent_history(),
                    name="weather-recent-history",
                )
            )
            if self._synoptic_weather is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_synoptic_weather(),
                        name="weather-synoptic-corroboration",
                    )
                )
            if self._nws_weather is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_nws_weather(),
                        name="weather-nws-contractual",
                    )
                )
            if self._weather_gov_timeseries is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_intl_timeseries(),
                        name="weather-intl-timeseries-contractual",
                    )
                )
            if self._hko is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_hko_weather(),
                        name="weather-hko-contractual",
                    )
                )
            if self._tgftp_cycle is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_tgftp_cycle(),
                        name="weather-tgftp-cycle-tail",
                    )
                )
            if self._nbm is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_nbm_forecast(),
                        name="weather-nbm-forecast-fallback",
                    )
                )
            if self._checkwx_corroboration is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_checkwx_corroboration(),
                        name="weather-checkwx-corroboration",
                    )
                )
            if self._weather_cache_store is not None:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_weather_cache_checkpoint(),
                        name="weather-observation-cache-checkpoint",
                    )
                )
            if self._distribution is not None:
                await self._restore_distribution()
                self._tasks.append(
                    asyncio.create_task(self._run_distribution(), name="weather-distribution-lane")
                )
            self._tasks.append(asyncio.create_task(self._run_paper(), name="weather-paper-shadow"))
            self._tasks.append(
                asyncio.create_task(
                    self._run_paper_market_reactor(),
                    name="weather-paper-market-reactor",
                )
            )
            self._tasks.append(
                asyncio.create_task(
                    self._run_paper_resolutions(),
                    name="weather-paper-resolution-reconciler",
                )
            )
        await self._telegram.start()

    @staticmethod
    async def _cancel_tasks(
        tasks: Sequence[asyncio.Task[None]], *, phase: str, timeout: float
    ) -> None:
        """Cancel a group of tasks and wait for them under a hard budget.

        Awaiting each task individually and unconditionally, as this used to
        do, means one task that never honours its cancellation blocks the whole
        shutdown forever. Stragglers are abandoned instead: the process is
        exiting, so a leaked task costs nothing, whereas a SIGKILL costs the
        queued state.
        """

        if not tasks:
            return
        for task in tasks:
            task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            logger.error(
                "Shutdown phase %r exceeded %.1fs; abandoning %d task(s): %s",
                phase,
                timeout,
                len(pending),
                ", ".join(sorted(task.get_name() for task in pending)),
            )

    async def _drain_persistence(self) -> None:
        if self._paper_persistence_task is None:
            return
        try:
            await asyncio.wait_for(
                self._paper_persistence_queue.join(),
                timeout=_SHUTDOWN_PERSISTENCE_DRAIN_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Paper persistence shutdown timed out with %d queued batches",
                self._paper_persistence_queue.qsize(),
            )
        await self._cancel_tasks(
            [self._paper_persistence_task],
            phase="paper persistence",
            timeout=_SHUTDOWN_PERSISTENCE_TASK_SECONDS,
        )
        self._paper_persistence_task = None

    async def _close_clients(self) -> None:
        """Close every HTTP/notification client concurrently, under one budget.

        Sequential `aclose()` calls gave each client an unbounded share of the
        shutdown window, so one unresponsive endpoint could starve the rest.
        """

        closers: dict[str, Coroutine[Any, Any, None]] = {
            "telegram": self._telegram.stop(),
            "gamma": self._client.aclose(),
            "clob": self._clob.aclose(),
            "weather": self._weather.aclose(),
            "primary_weather": self._primary_weather.aclose(),
            "source_verifier": self._source_verifier.aclose(),
            "forecast": self._forecast.aclose(),
            "database": self._database.close(),
        }
        optional = {
            "fast_weather": self._fast_weather,
            "twc_weather": self._twc_weather,
            "synoptic_weather": self._synoptic_weather,
            "checkwx_corroboration": self._checkwx_corroboration,
            "nws_weather": self._nws_weather,
            "weather_gov_timeseries": self._weather_gov_timeseries,
            "hko": self._hko,
            "nbm": self._nbm,
            "tgftp_cycle": self._tgftp_cycle,
        }
        for name, client in optional.items():
            if client is not None:
                closers[name] = client.aclose()
        tasks = [
            asyncio.create_task(closer, name=f"weather-shutdown-close-{name}")
            for name, closer in closers.items()
        ]
        done, pending = await asyncio.wait(
            tasks, timeout=_SHUTDOWN_CLIENT_TIMEOUT_SECONDS
        )
        for task in done:
            error = task.exception()
            if error is not None:
                # A client that fails to close cannot stop the shutdown; the
                # socket dies with the process either way.
                logger.warning(
                    "Shutdown close failed for %s: %s",
                    task.get_name(),
                    type(error).__name__,
                )
        if pending:
            logger.error(
                "Shutdown phase 'clients' exceeded %.1fs; abandoning: %s",
                _SHUTDOWN_CLIENT_TIMEOUT_SECONDS,
                ", ".join(sorted(task.get_name() for task in pending)),
            )
            for task in pending:
                task.cancel()

    async def stop(self) -> None:
        # Cancel the producers first so the persistence queue can reach a fixed
        # point below.
        await self._cancel_tasks(
            self._tasks, phase="runtime tasks", timeout=_SHUTDOWN_TASK_TIMEOUT_SECONDS
        )
        self._tasks.clear()

        # Drain persistence BEFORE the market streams. The previous order shut
        # the websockets down first, so a slow or wedged close handshake ran
        # out the systemd budget while paper state was still sitting in the
        # queue -- the one thing a SIGKILL must not be allowed to discard.
        await self._drain_persistence()
        # The producers above are gone, so the observation cache is at rest;
        # one last snapshot keeps the day's running extremes across the
        # restart that is about to happen.
        await self._save_weather_cache(force=True)
        await self._save_distribution()

        for stop_event in self._market_stream_stops:
            stop_event.set()
        await self._cancel_tasks(
            self._market_stream_tasks,
            phase="market streams",
            timeout=_SHUTDOWN_STREAM_TIMEOUT_SECONDS,
        )
        self._market_stream_tasks.clear()
        self._market_stream_stops.clear()
        self._market_stream_task = None
        self._market_stream_stop = None

        await self._close_clients()

    def _verified_source_set(self, now: datetime) -> frozenset[str]:
        ttl = timedelta(seconds=self._settings.resolution_source_verify_ttl_seconds)
        return frozenset(
            url
            for url, (accessible, checked_at) in self._verified_sources.items()
            if accessible and now - checked_at <= ttl
        )

    async def _verify_resolution_sources(
        self, sources: set[str], now: datetime
    ) -> None:
        """Health-check the resolution URLs whose verdict is missing or stale.

        Distinct URLs are far fewer than markets -- one per station -- so this
        stays cheap even though every market carries one.
        """

        ttl = timedelta(seconds=self._settings.resolution_source_verify_ttl_seconds)
        pending = [
            url
            for url in sources
            if url
            and (
                url not in self._verified_sources
                or now - self._verified_sources[url][1] > ttl
            )
        ]
        if not pending:
            return
        semaphore = asyncio.Semaphore(
            self._settings.resolution_source_verify_concurrency
        )

        async def check(url: str) -> tuple[str, bool]:
            async with semaphore:
                try:
                    health = await self._source_verifier.verify(url)
                except Exception:  # noqa: BLE001 - an error is simply "unproven"
                    return url, False
                return url, health.accessible

        for url, accessible in await asyncio.gather(
            *(check(url) for url in pending)
        ):
            self._verified_sources[url] = (accessible, now)
        # Only keep verdicts for URLs still present in the live universe.
        self._verified_sources = {
            url: value
            for url, value in self._verified_sources.items()
            if url in sources
        }
        self._paper_verified_source_count = sum(
            1 for accessible, _ in self._verified_sources.values() if accessible
        )
        self._paper_unverified_source_count = (
            len(self._verified_sources) - self._paper_verified_source_count
        )

    async def refresh(self) -> int:
        async with self._refresh_lock:
            events = [event async for event in self._client.iter_active_events()]
            now = datetime.now(UTC)
            rows = self._service.parse_events(events, self._verified_source_set(now))
            # Parsing is offline, so the first pass reveals which URLs exist.
            # Health-check them, and reparse when that changes any verdict so a
            # newly proven source takes effect in this cycle rather than the next.
            before = self._verified_source_set(now)
            await self._verify_resolution_sources(
                {
                    spec.resolution_source
                    for _, spec in rows
                    if spec.resolution_source
                },
                now,
            )
            after = self._verified_source_set(now)
            if after != before:
                rows = self._service.parse_events(events, after)
            # Discovery must keep trading from the fresh Gamma snapshot even
            # when the audit database is unavailable.
            self._read_model.replace(rows)
            self._paper_entry_inputs_revision += 1
            self._paper_force_full_entry_sweep = True
            self.last_success_at = datetime.now(UTC)
            try:
                await self._repository.upsert(rows)
            except Exception as exc:
                self.last_error = type(exc).__name__
                logger.warning(
                    "Discovery refreshed %d markets in memory; database unavailable: %s",
                    len(rows),
                    type(exc).__name__,
                )
            else:
                self.last_error = None
                logger.info("Discovery refresh persisted %d temperature markets", len(rows))
            return len(rows)

    async def _run(self) -> None:
        while True:
            try:
                # Bound the cycle. A refresh parked on an await that never
                # completes raises nothing, so without this the universe
                # silently freezes at whatever it last held and the loop never
                # reaches the next iteration.
                await asyncio.wait_for(
                    self.refresh(),
                    timeout=self._settings.discovery_refresh_timeout_seconds,
                )
            except TimeoutError:
                self.last_error = "discovery_refresh_timeout"
                logger.warning(
                    "Discovery refresh exceeded %.0fs and was abandoned; retrying",
                    self._settings.discovery_refresh_timeout_seconds,
                )
            # The daemon must retain the last valid snapshot across transient provider/DB errors.
            except Exception as exc:
                self.last_error = type(exc).__name__
                logger.exception("Discovery refresh failed")
            await asyncio.sleep(self._settings.discovery_interval_seconds)

    async def _run_paper(self) -> None:
        while True:
            # Clear before the cycle so an observation arriving during the
            # cycle remains set and triggers another pass immediately after it.
            self._paper_cycle_wakeup.clear()
            try:
                if not self._read_model.markets:
                    await self.refresh()
                await self.paper_cycle()
            except Exception as exc:
                self._paper.last_error = type(exc).__name__
                logger.exception("Paper/shadow cycle failed")
                self._sync_paper_read_model()
            try:
                await asyncio.wait_for(
                    self._paper_cycle_wakeup.wait(),
                    timeout=self._settings.paper_cycle_seconds,
                )
            except TimeoutError:
                pass

    async def _run_paper_data(self) -> None:
        """Preload observations and ensembles outside the execution hot path."""

        while True:
            try:
                if self._read_model.markets:
                    async with self._paper_data_lock:
                        now = datetime.now(UTC)
                        if self._fast_weather is not None:
                            station_count = min(
                                len(self._active_observation_station_ids(now)),
                                self._fast_weather.station_limit,
                            )
                            # Only a metered provider needs its calls spread
                            # across the day; an unmetered one runs at the floor.
                            budget = self._fast_weather.daily_request_budget
                            budget_interval = (
                                86_400
                                * self._fast_weather.requests_per_refresh(station_count)
                                / budget
                                if budget
                                else 0.0
                            )
                            fast_interval = max(
                                self._settings.paper_fast_weather_refresh_seconds,
                                budget_interval,
                            )
                            self._paper_fast_weather_effective_interval_seconds = fast_interval
                            if (
                                self._fast_weather_refreshed_at is None
                                or (now - self._fast_weather_refreshed_at).total_seconds()
                                >= fast_interval
                            ):
                                await self._refresh_fast_weather(now)
                        if (
                            self._weather_refreshed_at is None
                            or now - self._weather_refreshed_at
                            >= timedelta(seconds=self._settings.paper_weather_refresh_seconds)
                        ):
                            await self._refresh_weather(now)
                        retry_station_ids = {
                            station_id
                            for station_id, retry_until in (
                                self._primary_source_retry_until.items()
                            )
                            if retry_until >= now
                            and (
                                station_id not in self._primary_source_last_station_refresh
                                or now - self._primary_source_last_station_refresh[station_id]
                                >= timedelta(
                                    seconds=(
                                        self._settings.paper_primary_source_priority_refresh_seconds
                                    )
                                )
                            )
                        }
                        full_primary_due = bool(
                            self._primary_source_full_refreshed_at is None
                            or now - self._primary_source_full_refreshed_at
                            >= timedelta(
                                seconds=(self._settings.paper_primary_source_refresh_seconds)
                            )
                        )
                        if full_primary_due or retry_station_ids:
                            await self._refresh_primary_sources(
                                now,
                                station_ids=None if full_primary_due else retry_station_ids,
                            )
                        active_station_dates = set(self._active_forecast_stations(now))
                        self._forecast_attempted_station_ids.intersection_update(
                            active_station_dates
                        )
                        requestable = self._requestable_forecast_station_ids(now)
                        forecast_due = (
                            self._forecast_refreshed_at is None
                            or now - self._forecast_refreshed_at
                            >= timedelta(
                                seconds=self._forecast_refresh_interval_seconds(now)
                            )
                        )
                        new_forecast_station_ids = {
                            station_id
                            for station_id, _ in requestable
                            - self._forecast_attempted_station_ids
                        }
                        if self._settings.paper_forecast_ensemble_enabled and (
                            forecast_due or new_forecast_station_ids
                        ):
                            await self._refresh_forecasts(
                                now,
                                station_ids=(
                                    None if forecast_due else new_forecast_station_ids
                                ),
                            )
                            await self._persist_forecast_usage_checkpoint()
            except Exception as exc:
                # Cached data remains usable within its normal freshness limits.
                # Provider latency or failure must never freeze book processing.
                self._paper_forecast_refresh_error = type(exc).__name__
                logger.exception("Paper weather/forecast preload failed")
            await asyncio.sleep(self._settings.paper_data_loop_seconds)

    async def _run_hot_weather(self) -> None:
        """Keep the bounded first-mover METAR lane outside slower preload work."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_hot_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the independent task alive
                self._paper_hot_weather_refresh_error = type(exc).__name__
                logger.warning(
                    "Priority METAR loop unavailable; full NOAA refresh remains active: %s",
                    type(exc).__name__,
                )
            try:
                await asyncio.wait_for(
                    self._paper_hot_weather_wakeup.wait(),
                    timeout=self._settings.paper_hot_weather_refresh_seconds,
                )
            except TimeoutError:
                pass
            finally:
                self._paper_hot_weather_wakeup.clear()

    async def _run_twc_weather(self) -> None:
        """Poll TWC independently so comparison traffic cannot block trading."""

        while True:
            interval = float(self._settings.twc_refresh_seconds)
            try:
                now = datetime.now(UTC)
                station_ids = self._active_observation_station_ids(now)
                self._paper_twc_weather_station_count = len(station_ids)
                priority_station_ids = self._priority_observation_station_ids(
                    now, limit=self._settings.twc_priority_station_count
                )
                if priority_station_ids and self._twc_weather is not None:
                    # CoD accepts one ICAO per request. Spread complete sweeps
                    # over the day so the 50k/day trial cap cannot be exceeded.
                    # Only the most actionable stations use this fast lane;
                    # NOAA continues to cover the complete market universe.
                    budget_interval = (
                        86_400
                        * len(priority_station_ids)
                        / self._settings.twc_daily_request_budget
                    )
                    interval = max(interval, budget_interval)
                    self._paper_twc_weather_effective_interval_seconds = interval
                    await self._refresh_twc_weather(now, priority_station_ids)
            except Exception as exc:  # noqa: BLE001 - keep comparison task alive
                self._paper_twc_weather_refresh_error = type(exc).__name__
                logger.warning(
                    "TWC comparison refresh unavailable; execution feeds remain active: %s",
                    type(exc).__name__,
                )
            await asyncio.sleep(interval)

    async def _refresh_recent_history(self, now: datetime) -> None:
        """Rebuild each active station's last N completed local days of
        daily extremes from the METAR archive (one batched fetch)."""

        days = self._settings.paper_probabilistic_recent_history_days
        if days <= 0:
            return
        station_ids = self._active_observation_station_ids(now)
        if not station_ids:
            return
        timezones: dict[str, str] = {}
        for spec in self._read_model.specs.values():
            station_id = (spec.station_id or "").upper()
            if station_id and spec.timezone and station_id not in timezones:
                timezones[station_id] = spec.timezone
        observations = await self._weather.observations_for_stations(
            station_ids, hours=(days + 1) * 24
        )
        grouped: dict[str, dict[date, list[Decimal]]] = {}
        for observation in observations:
            station_id = observation.station_id.upper()
            timezone_info = ZoneInfo(timezones.get(station_id, "UTC"))
            local_date = observation.observed_at.astimezone(timezone_info).date()
            grouped.setdefault(station_id, {}).setdefault(local_date, []).append(
                observation.temperature_celsius
            )
        cache: dict[str, tuple[tuple[date, Decimal, Decimal], ...]] = {}
        for station_id, by_day in grouped.items():
            today = now.astimezone(ZoneInfo(timezones.get(station_id, "UTC"))).date()
            cache[station_id] = tuple(
                (local_date, max(values), min(values))
                for local_date, values in sorted(by_day.items(), reverse=True)
                # A day is only evidence once it is over; today's running
                # extreme is the live extrema's job.
                if local_date < today
            )[:days]
        self._recent_extremes_cache = cache
        self._recent_history_refreshed_at = now
        self._recent_history_refresh_error = None

    async def _run_recent_history(self) -> None:
        while True:
            try:
                await self._refresh_recent_history(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the advisory feed alive
                self._recent_history_refresh_error = type(exc).__name__
                logger.warning("Recent-history refresh unavailable: %s", type(exc).__name__)
            # The task starts before discovery has produced any spec, so the
            # first pass usually sees no active station; retry on a short
            # clock until the cache is populated, then settle to the hourly one.
            await asyncio.sleep(
                float(self._settings.recent_history_refresh_seconds)
                if self._recent_extremes_cache
                else 30.0
            )

    async def _run_synoptic_weather(self) -> None:
        """Poll Synoptic as a second, independent US-station feed.

        One request covers every station -- unlike TWC's per-ICAO calls --
        so there is no per-request budget to spread over the day.
        """

        while True:
            try:
                await self._refresh_synoptic_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep comparison task alive
                self._paper_synoptic_refresh_error = type(exc).__name__
                logger.warning(
                    "Synoptic corroboration refresh unavailable; execution feeds remain active: %s",
                    type(exc).__name__,
                )
            await asyncio.sleep(self._settings.synoptic_refresh_seconds)

    async def _refresh_synoptic_weather(self, now: datetime) -> None:
        if self._synoptic_weather is None:
            return
        # The free tier only serves US stations. Asking for the international
        # ones every poll returned nothing for them and inflated the provider's
        # failure counter on every cycle (37 of 48 "failing" was just non-US
        # coverage, not an outage). Restrict the request to the stations it can
        # actually answer so the health metric stays meaningful.
        station_ids = [
            station_id
            for station_id in self._active_observation_station_ids(now)
            if station_id.startswith("K")
        ]
        self._paper_synoptic_station_count = len(station_ids)
        if not station_ids:
            return
        observations = await self._synoptic_weather.latest_observations_for_stations(
            station_ids
        )
        self._ingest_weather_observations(observations, now)
        self._paper_synoptic_covered_station_count = len(observations)
        self._paper_synoptic_refresh_error = None

    async def _run_checkwx_corroboration(self) -> None:
        """Poll CheckWX as a second, independent *global* station feed.

        Synoptic's free tier only covers US stations, so it gives US markets
        real two-source corroboration while international ones stay on a
        single source. CheckWX is a genuine worldwide METAR aggregator, so
        this closes that gap -- it never competes with tgftp for the fast
        lane, it only ever confirms or disputes what the fast lane and
        primary source already said. Billed per request, so calls are spread
        across the day against the same budget as the fast-lane fallback use.
        """

        interval = float(self._settings.checkwx_corroboration_refresh_seconds)
        while True:
            try:
                if self._checkwx_corroboration is not None:
                    now = datetime.now(UTC)
                    station_ids = self._active_observation_station_ids(now)
                    self._paper_checkwx_corroboration_station_count = len(station_ids)
                    priority_cfg = (
                        self._settings.checkwx_corroboration_priority_refresh_seconds
                    )
                    # Between full sweeps the loop ticks at the priority cadence;
                    # with no priority lane it ticks at the full-sweep cadence.
                    base_interval = (
                        float(priority_cfg)
                        if priority_cfg > 0
                        else float(self._settings.checkwx_corroboration_refresh_seconds)
                    )
                    station_count = min(
                        len(station_ids), self._checkwx_corroboration.station_limit
                    )
                    budget = self._checkwx_corroboration.daily_request_budget
                    budget_interval = (
                        86_400
                        * self._checkwx_corroboration.requests_per_refresh(station_count)
                        / budget
                        if budget
                        else 0.0
                    )
                    interval = max(base_interval, budget_interval)
                    self._paper_checkwx_corroboration_effective_interval_seconds = interval
                    if station_ids:
                        full_due = (
                            priority_cfg <= 0
                            or self._checkwx_corroboration_full_refreshed_at is None
                            or (
                                now - self._checkwx_corroboration_full_refreshed_at
                            ).total_seconds()
                            >= self._settings.checkwx_corroboration_refresh_seconds
                        )
                        if full_due:
                            targets = station_ids
                        else:
                            targets = self._priority_observation_station_ids(now)
                            self._paper_checkwx_corroboration_priority_station_count = len(
                                targets
                            )
                        if targets:
                            observations = (
                                await self._checkwx_corroboration.latest_observations_for_stations(
                                    targets
                                )
                            )
                            self._ingest_weather_observations(observations, now)
                            self._paper_checkwx_corroboration_refresh_error = None
                            self._checkwx_corroboration_refreshed_at = now
                            if full_due:
                                self._paper_checkwx_corroboration_covered_station_count = (
                                    len(observations)
                                )
                                self._checkwx_corroboration_full_refreshed_at = now
            except Exception as exc:  # noqa: BLE001 - keep comparison task alive
                self._paper_checkwx_corroboration_refresh_error = type(exc).__name__
                logger.warning(
                    "CheckWX corroboration refresh unavailable; execution feeds remain active: %s",
                    type(exc).__name__,
                )
            await asyncio.sleep(interval)

    async def _run_paper_resolutions(self) -> None:
        """Reconcile inventory that has left active Gamma discovery."""

        while True:
            try:
                await self._reconcile_paper_resolutions()
            except Exception as exc:
                self._paper_resolution_error = type(exc).__name__
                logger.exception("Paper market resolution reconciliation failed")
            await asyncio.sleep(self._settings.paper_market_resolution_refresh_seconds)

    async def _reconcile_paper_resolutions(self) -> None:
        market_ids = sorted(
            set(self._paper.positions)
            | {
                order.market_id
                for order in self._paper.orders.values()
                if order.status in {"OPEN", "PARTIAL"}
            }
        )
        if not market_ids:
            self._paper_resolution_last_checked_at = datetime.now(UTC)
            self._paper_resolution_error = None
            self._paper_resolution_checked_count = 0
            self._paper_resolution_closed_unresolved_count = 0
            return
        semaphore = asyncio.Semaphore(self._settings.paper_market_resolution_max_concurrency)

        async def fetch(market_id: str) -> MarketResolution:
            async with semaphore:
                return await self._client.get_market_resolution(market_id)

        results = await asyncio.gather(
            *(fetch(market_id) for market_id in market_ids),
            return_exceptions=True,
        )
        checked_at = datetime.now(UTC)
        changed = False
        failures: list[str] = []
        closed_unresolved = 0
        async with self._paper_lock:
            for market_id, result in zip(market_ids, results, strict=True):
                if isinstance(result, BaseException):
                    failures.append(type(result).__name__)
                    continue
                if not result.closed:
                    continue
                status = self._paper.reconcile_closed_market(
                    market_id,
                    result.outcome_prices if result.resolved else {},
                    checked_at,
                )
                if status == "settled_win":
                    self._paper_resolution_settled_wins += 1
                    changed = True
                elif status == "settled_loss":
                    self._paper_resolution_settled_losses += 1
                    changed = True
                elif status == "orders_cancelled":
                    changed = True
                elif status == "closed_unresolved_orders_cancelled":
                    closed_unresolved += 1
                    changed = True
                elif status == "closed_unresolved":
                    closed_unresolved += 1
            self._paper_resolution_last_checked_at = checked_at
            self._paper_resolution_checked_count = len(market_ids)
            self._paper_resolution_closed_unresolved_count = closed_unresolved
            self._paper_resolution_error = ",".join(sorted(set(failures))) or None
            if changed:
                self._sync_paper_read_model()
                self._notify_paper_events()
                batch = self._paper_persistence_batch((), include_state=True)
            else:
                batch = None
        if batch is not None:
            await self._enqueue_persistence(batch)

    async def _run_paper_market_reactor(self) -> None:
        """Evaluate entries and exits on every synchronized CLOB update."""

        streams: tuple[MarketWebSocketClient, ...] = ()
        versions: dict[MarketWebSocketClient, int] = {}
        while True:
            current_streams = tuple(self._market_streams)
            if current_streams != streams:
                streams = current_streams
                versions = {stream: stream.update_version for stream in streams}
            if not streams:
                await asyncio.sleep(0.1)
                continue
            waiters = {
                asyncio.create_task(stream.wait_for_update(versions[stream], timeout=1.0)): stream
                for stream in streams
            }
            done, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            update_detected = False
            for task in done:
                stream = waiters[task]
                previous_version = versions[stream]
                versions[stream] = task.result()
                update_detected = update_detected or versions[stream] != previous_version
            update_detected = update_detected or any(
                stream.update_version != versions.get(stream, 0) for stream in streams
            )
            if update_detected and self._settings.paper_market_reactor_coalesce_ms > 0:
                await asyncio.sleep(self._settings.paper_market_reactor_coalesce_ms / 1000)
            for stream in streams:
                if stream.update_version == versions.get(stream, 0):
                    # A completed timeout has no data; another shard may have
                    # caused this wake-up.
                    updated_token_ids = stream.drain_updated_token_ids()
                else:
                    versions[stream] = stream.update_version
                    updated_token_ids = stream.drain_updated_token_ids()
                if not updated_token_ids:
                    continue
                candidates, books = self._stream_update_candidates(stream, updated_token_ids)
                if not books:
                    continue
                persistence_batch: _PaperPersistenceBatch | None = None
                async with self._paper_lock:
                    reaction_at = datetime.now(UTC)
                    source_timestamp_ms = max(
                        (
                            book.timestamp_ms
                            for book in books.values()
                            if book.timestamp_ms is not None
                        ),
                        default=None,
                    )
                    self._paper_last_reaction_latency_ms = (
                        max(
                            0.0,
                            reaction_at.timestamp() * 1000 - source_timestamp_ms,
                        )
                        if source_timestamp_ms is not None
                        else None
                    )
                    self._paper_last_market_update_at = reaction_at
                    self._paper_market_update_count += 1
                    self._promote_actionable_stations(candidates, reaction_at)
                    entry_block = self._paper_entry_block_reason()
                    changed, signals = self._paper.market_update(
                        candidates,
                        books,
                        reaction_at,
                        stream.drain_trades(),
                        allow_new_entries=entry_block is None,
                        entry_block_reason=entry_block or "operator_paused",
                    )
                    # Order-book telemetry is useful even when no cash/share
                    # state changed; keep the API view current -- but at a
                    # bounded rate, not on literally every event.
                    self._sync_paper_read_model(throttled=True)
                    if changed:
                        self._notify_paper_events()
                        self._maybe_send_daily_summary(reaction_at)
                        audited_signals = self._signal_audit.select(signals)
                        persistence_batch = self._paper_persistence_batch(
                            audited_signals,
                            include_state=True,
                        )
                        logger.info(
                            "Paper market reaction queued latency_ms=%.1f "
                            "positions=%d orders=%d trades=%d",
                            self._paper_last_reaction_latency_ms or 0.0,
                            len(self._paper.positions),
                            len(self._paper.orders),
                            len(self._paper.closed_trades),
                        )
                if persistence_batch is not None:
                    await self._enqueue_persistence(persistence_batch)

    async def paper_cycle(self) -> None:
        cycle_started = perf_counter()
        now = datetime.now(UTC)
        cycle_input_revision = self._paper_entry_inputs_revision
        outcome_pairs = self._outcome_pairs()
        prepared: list[
            tuple[
                DiscoveredMarket,
                ResolutionSpec,
                QuestionTemperatureRange,
                StationExtrema,
                str,
                str,
            ]
        ] = []
        token_ids: list[str] = []
        self._paper_discovered_market_count = sum(
            1 for spec in self._read_model.specs.values() if self._is_market_local_today(spec, now)
        )
        for market in self._read_model.markets.values():
            spec = self._read_model.specs.get(market.market_id)
            if (
                spec is None
                or not self._is_market_local_today(spec, now)
                or not spec.station_id
                or not spec.timezone
            ):
                continue
            represented = self._question_parser.parse(market.question)
            assert spec.local_date is not None
            # Judge an hourly-view market from the same rows its contract
            # reads (see `_compute_extrema`); every other market keeps the
            # full blended history.
            extrema = self._extrema(
                spec.station_id,
                spec.timezone,
                spec.local_date,
                hourly_only=spec.hourly_data_only,
                routine_metar=spec.routine_metar_only,
            )
            no_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "no"),
                None,
            )
            yes_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "yes"),
                None,
            )
            if represented is None or extrema is None or no_outcome is None or yes_outcome is None:
                continue
            prepared.append(
                (
                    market,
                    spec,
                    represented,
                    extrema,
                    no_outcome.token_id,
                    yes_outcome.token_id,
                )
            )
            token_ids.extend((no_outcome.token_id, yes_outcome.token_id))
        self._paper_prepared_market_count = len(prepared)
        self._paper_station_count = len({item[1].station_id for item in prepared})
        self._paper_weather_station_count = len({item[3].station_id for item in prepared})
        retained_token_ids = [position.token_id for position in self._paper.positions.values()] + [
            order.token_id
            for order in self._paper.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
        ]
        retained_stream_token_ids = set(retained_token_ids)
        for token_id in tuple(retained_token_ids):
            pair = outcome_pairs.get(token_id)
            retained_stream_token_ids.update(pair or ())
        token_ids.extend(position.token_id for position in self._paper.positions.values())
        token_ids.extend(
            order.token_id
            for order in self._paper.orders.values()
            if order.status in {"OPEN", "PARTIAL"}
        )
        # A bootstrap cycle can run before the first weather data arrives.
        # An empty request must not delay the first real books by a full interval.
        reconcile_due = bool(token_ids) and (
            self._book_reconciled_at is None
            or now - self._book_reconciled_at
            >= timedelta(seconds=self._settings.paper_book_reconcile_seconds)
        )
        reconciled_now = False
        if reconcile_due:
            try:
                reconciled = await self._clob.books(token_ids)
            except Exception:
                if not self._book_cache:
                    raise
                logger.warning("CLOB REST reconciliation failed; retaining fresh stream cache")
            else:
                self._book_cache.update(
                    {token_id: book.clone() for token_id, book in reconciled.items()}
                )
                for stream in self._market_streams:
                    for token_id, rest_book in reconciled.items():
                        stream_book = stream.books.get(token_id)
                        if stream_book is not None and not stream_book.synchronized:
                            # Repair only the isolated token. Replacing an
                            # entire shard would discard hundreds of valid,
                            # newer WebSocket books.
                            stream.books[token_id] = rest_book.clone()
                self._book_reconciled_at = now
                reconciled_now = True
        for stream in self._market_streams:
            stream_validation_ms: int | None = None
            if (
                stream.connected
                and stream.last_message_at is not None
                and now - stream.last_message_at <= timedelta(seconds=15)
            ):
                # PONGs prove that the subscription is alive. A synchronized
                # token that remained silent is still current: Polymarket
                # would have pushed any price mutation over this connection.
                stream_validation_ms = int(now.timestamp() * 1000)
            for token_id, stream_book in stream.books.items():
                if token_id not in token_ids or not stream_book.synchronized:
                    continue
                cached_book = self._book_cache.get(token_id)
                live_book = stream_book.clone()
                if stream_validation_ms is not None:
                    live_book.validated_at_ms = stream_validation_ms
                if cached_book is not None:
                    live_book.tick_size = cached_book.tick_size
                    live_book.min_order_size = cached_book.min_order_size
                    if (
                        cached_book.received_at_ms is not None
                        and live_book.received_at_ms is not None
                        and live_book.received_at_ms < cached_book.received_at_ms
                    ):
                        # A quiet WebSocket token can retain an old initial
                        # snapshot. Never let it overwrite a REST snapshot that
                        # was received more recently.
                        if stream_validation_ms is not None:
                            cached_book.validated_at_ms = stream_validation_ms
                        continue
                self._book_cache[token_id] = live_book
        books = {
            token_id: self._book_cache[token_id].clone()
            for token_id in set(token_ids)
            if token_id in self._book_cache
        }
        if self._race_log is not None:
            try:
                self._race_log.observe_pending_books(datetime.now(UTC), books)
            except OSError as exc:
                logger.warning("Delayed race log unavailable: %s", type(exc).__name__)
        for _, _, _, _, no_token_id, yes_token_id in prepared:
            no_book = books.get(no_token_id)
            yes_book = books.get(yes_token_id)
            if no_book is not None and yes_book is not None:
                merge_complementary_liquidity(no_book, yes_book)
        candidates: list[PaperCandidate] = []
        # Grouping observations by source scans the whole weather cache, so do
        # it once per market rather than once per outcome and contractual look-up.
        secondary_by_station: dict[tuple[str, date], tuple[StationExtrema, ...]] = {}
        for market, spec, represented, extrema, no_token_id, yes_token_id in prepared:
            station_key = ((spec.station_id or "").upper(), spec.local_date)
            if station_key not in secondary_by_station:
                secondary_by_station[station_key] = self._secondary_extrema_by_source(
                    station_key[0], spec.timezone or "UTC", spec.local_date
                )
            secondary = secondary_by_station[station_key]
            contractual = self._contractual_extrema(spec, secondary)
            if spec.routine_metar_only:
                # No other feed can tell SPECI from routine, so none may act as
                # an independent seal for this market (first-mover included).
                secondary = (contractual,) if contractual is not None else ()
            recent_history = tuple(
                item
                for item in self._recent_extremes_cache.get(station_key[0], ())
                if item[0] < spec.local_date
            )
            if no_token_id in books:
                no_book = books[no_token_id]
                candidates.append(
                    PaperCandidate(
                        market=market,
                        spec=spec,
                        represented=represented,
                        extrema=extrema,
                        token_id=no_token_id,
                        book=no_book,
                        forecast=self._candidate_forecast(station_key),
                        primary_extrema=contractual,
                        secondary_extrema=secondary,
                        outcome="No",
                        tick_size=no_book.tick_size,
                        min_order_size=no_book.min_order_size,
                        recent_daily_extremes=recent_history,
                    )
                )
            if yes_token_id in books:
                yes_book = books[yes_token_id]
                candidates.append(
                    PaperCandidate(
                        market=market,
                        spec=spec,
                        represented=represented,
                        extrema=extrema,
                        token_id=yes_token_id,
                        book=yes_book,
                        forecast=self._candidate_forecast(station_key),
                        primary_extrema=contractual,
                        secondary_extrema=secondary,
                        outcome="Yes",
                        tick_size=yes_book.tick_size,
                        min_order_size=yes_book.min_order_size,
                        recent_daily_extremes=recent_history,
                    )
                )
        self._paper_candidate_count = len(candidates)
        self._paper_forecast_station_count = len(
            {
                candidate.spec.station_id
                for candidate in candidates
                if candidate.forecast is not None
            }
        )
        if reconciled_now or not self._paper_hot_stream_tokens:
            self._paper_hot_stream_tokens = self._select_hot_stream_tokens(
                candidates,
                outcome_pairs,
                tuple(retained_stream_token_ids),
            )
        await self._ensure_market_stream(list(self._paper_hot_stream_tokens))
        persistence_batch: _PaperPersistenceBatch | None = None
        async with self._paper_lock:
            self._paper_candidates = {candidate.token_id: candidate for candidate in candidates}
            self._paper_outcome_pairs = outcome_pairs
            stream_entry_ready = self._market_stream_connected()
            entry_block = self._paper_entry_block_reason()
            pending_station_ids = set(self._paper_pending_entry_station_ids)
            evaluate_full_entries = bool(
                stream_entry_ready
                and (not self._paper_stream_was_entry_ready or self._paper_force_full_entry_sweep)
            )
            evaluate_targeted_entries = bool(
                stream_entry_ready and not evaluate_full_entries and pending_station_ids
            )
            entry_candidates = (
                candidates
                if evaluate_full_entries
                else [
                    candidate
                    for candidate in candidates
                    if (candidate.spec.station_id or "").upper() in pending_station_ids
                ]
            )
            changed, new_signals = self._paper.cycle(
                candidates,
                now,
                [trade for stream in self._market_streams for trade in stream.drain_trades()],
                allow_new_entries=stream_entry_ready and entry_block is None,
                evaluate_entries=(evaluate_full_entries or evaluate_targeted_entries),
                entry_candidates=entry_candidates,
                entry_block_reason=entry_block or "market_stream_disconnected",
            )
            self._paper_stream_was_entry_ready = stream_entry_ready
            if evaluate_full_entries:
                self._paper_last_full_entry_revision = cycle_input_revision
                if self._paper_entry_inputs_revision == cycle_input_revision:
                    self._paper_force_full_entry_sweep = False
                    self._paper_pending_entry_station_ids.clear()
                self._paper_full_entry_sweep_count += 1
            elif evaluate_targeted_entries:
                if self._paper_entry_inputs_revision == cycle_input_revision:
                    self._paper_pending_entry_station_ids.difference_update(pending_station_ids)
                self._paper_targeted_entry_sweep_count += 1
                self._paper_targeted_entry_candidate_count += len(entry_candidates)
            else:
                self._paper_maintenance_sweep_count += 1
            self._sync_paper_read_model()
            self._notify_paper_events()
            self._maybe_send_daily_summary(now)
            audited_signals = self._signal_audit.select(new_signals)
            persistence_batch = self._paper_persistence_batch(
                audited_signals,
                include_state=changed or (
                    self._paper_local_checkpoint_retry_at is not None
                    and now >= self._paper_local_checkpoint_retry_at
                ),
            )
        if persistence_batch is not None:
            await self._enqueue_persistence(persistence_batch)
        self._paper_last_cycle_ms = (perf_counter() - cycle_started) * 1000

    def _outcome_pairs(self) -> dict[str, tuple[str, str]]:
        pairs: dict[str, tuple[str, str]] = {}
        for market in self._read_model.markets.values():
            no_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "no"),
                None,
            )
            yes_outcome = next(
                (item for item in market.outcomes if item.label.casefold() == "yes"),
                None,
            )
            if no_outcome is None or yes_outcome is None:
                continue
            pair = (no_outcome.token_id, yes_outcome.token_id)
            pairs[no_outcome.token_id] = pair
            pairs[yes_outcome.token_id] = pair
        return pairs

    def _stream_update_candidates(
        self,
        stream: MarketWebSocketClient,
        updated_token_ids: set[str],
    ) -> tuple[list[PaperCandidate], dict[str, LocalOrderBook]]:
        relevant_token_ids: set[str] = set()
        pairs: set[tuple[str, str]] = set()
        for token_id in updated_token_ids:
            pair = self._paper_outcome_pairs.get(token_id)
            if pair is None:
                relevant_token_ids.add(token_id)
                continue
            pairs.add(pair)
            relevant_token_ids.update(pair)
        books: dict[str, LocalOrderBook] = {}
        for token_id in relevant_token_ids:
            cached_book = self._book_cache.get(token_id)
            stream_book = stream.books.get(token_id)
            stream_is_current = bool(
                stream_book is not None
                and stream_book.synchronized
                and not (
                    cached_book is not None
                    and cached_book.received_at_ms is not None
                    and stream_book.received_at_ms is not None
                    and stream_book.received_at_ms < cached_book.received_at_ms
                )
            )
            if not stream_is_current:
                if cached_book is not None and cached_book.synchronized:
                    books[token_id] = cached_book.clone()
                continue
            assert stream_book is not None
            raw_book = stream_book.clone()
            if cached_book is not None:
                raw_book.tick_size = cached_book.tick_size
                raw_book.min_order_size = cached_book.min_order_size
            self._book_cache[token_id] = raw_book
            books[token_id] = raw_book.clone()
        for no_token_id, yes_token_id in pairs:
            no_book = books.get(no_token_id)
            yes_book = books.get(yes_token_id)
            if no_book is not None and yes_book is not None:
                merge_complementary_liquidity(no_book, yes_book)
        candidates = [
            replace(candidate, book=books[token_id])
            for token_id, candidate in self._paper_candidates.items()
            if token_id in books
        ]
        return candidates, books

    async def _ensure_market_stream(self, token_ids: list[str]) -> None:
        normalized = tuple(sorted(set(token_ids)))
        if not normalized:
            return
        shard_size = self._settings.paper_market_stream_max_tokens
        shards = tuple(
            normalized[index : index + shard_size]
            for index in range(0, len(normalized), shard_size)
        )
        if (
            shards == self._market_stream_token_shards
            and self._market_stream_tasks
            and all(not task.done() for task in self._market_stream_tasks)
        ):
            return
        for stop in self._market_stream_stops:
            stop.set()
        for task in self._market_stream_tasks:
            task.cancel()
        for task in self._market_stream_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except (
                ConnectionClosed,
                OrderBookDesynchronizedError,
                WebSocketException,
            ) as exc:
                logger.warning("Restarting failed market stream: %s", type(exc).__name__)
            except Exception as exc:
                # A completed stream task must never poison every future paper
                # cycle. Rebuild the shard and keep exits alive from REST.
                logger.exception(
                    "Replacing unexpectedly failed market stream: %s",
                    type(exc).__name__,
                )
        self._market_streams = [MarketWebSocketClient() for _ in shards]
        self._market_stream_stops = [asyncio.Event() for _ in shards]
        self._market_stream_tasks = [
            asyncio.create_task(
                stream.run(list(shard), stop),
                name=f"weather-clob-market-stream-{index}",
            )
            for index, (stream, shard, stop) in enumerate(
                zip(self._market_streams, shards, self._market_stream_stops),
                start=1,
            )
        ]
        self._market_stream = self._market_streams[0]
        self._market_stream_stop = self._market_stream_stops[0]
        self._market_stream_task = self._market_stream_tasks[0]
        self._market_stream_token_shards = shards
        self._market_stream_tokens = normalized

    def _select_hot_stream_tokens(
        self,
        candidates: Sequence[PaperCandidate],
        outcome_pairs: dict[str, tuple[str, str]],
        retained_token_ids: Sequence[str],
    ) -> tuple[str, ...]:
        """Cover the full universe, ranking only if the shard budget is exceeded."""

        maximum_tokens = (
            self._settings.paper_market_stream_max_tokens
            * self._settings.paper_market_stream_max_connections
        )
        complete_universe = set(retained_token_ids) | {
            candidate.token_id for candidate in candidates
        }
        if len(complete_universe) <= maximum_tokens:
            return tuple(sorted(complete_universe))

        ranked_markets: dict[str, tuple[Decimal, Decimal, Decimal, tuple[str, ...]]] = {}
        for candidate in candidates:
            ask = candidate.book.best_ask
            if ask is None:
                continue
            forecast_yes = self._paper._forecast_probability_yes(candidate)
            if forecast_yes is None:
                confidence = Decimal(0)
            elif candidate.outcome == "Yes":
                confidence = forecast_yes
            else:
                confidence = Decimal(1) - forecast_yes
            if self._settings.paper_reference_entry_floor <= ask <= Decimal("0.98"):
                price_tier = Decimal(3)
            elif ask == Decimal("0.99"):
                price_tier = Decimal(2)
            elif Decimal("0.60") <= ask < Decimal(1):
                price_tier = Decimal(1)
            else:
                price_tier = Decimal(0)
            pair = outcome_pairs.get(candidate.token_id) or (candidate.token_id,)
            # Actionable books keep both outcomes for synthetic liquidity. For
            # pre-entry 1.00 books, watch the high-confidence token itself so a
            # sudden 0.97 ask can be detected without spending two stream slots.
            watch_tokens = pair if price_tier > 0 else (candidate.token_id,)
            score = (
                price_tier,
                confidence,
                -abs(ask - self._settings.paper_reference_target_entry),
                watch_tokens,
            )
            previous = ranked_markets.get(candidate.market.market_id)
            if previous is None or score[:3] > previous[:3]:
                ranked_markets[candidate.market.market_id] = score

        selected = set(retained_token_ids)
        for _, _, _, pair in sorted(
            ranked_markets.values(), key=lambda item: item[:3], reverse=True
        ):
            if len(selected | set(pair)) > maximum_tokens:
                continue
            selected.update(pair)
        return tuple(sorted(selected))

    async def _refresh_weather(self, now: datetime) -> None:
        station_ids = self._active_observation_station_ids(now)
        # Only this provider's own rows prove the station's history is loaded.
        # The fast loops (tgftp/synoptic/checkwx) start alongside this one and
        # each drops a single *latest* row into the cache first, which used to
        # make a freshly restarted process treat every station as already
        # bootstrapped and fetch just two hours -- the day's earlier minimum
        # was then simply missing until the next restart. The same test sizes
        # the window after a restore: a station whose newest row is older than
        # the incremental window gets the gap refetched instead.
        latest_by_station: dict[str, datetime] = {}
        for (cached_station, _), observation in self._weather_cache.items():
            if observation.source != self._weather.name:
                continue
            previous = latest_by_station.get(cached_station)
            if previous is None or observation.observed_at > previous:
                latest_by_station[cached_station] = observation.observed_at
        groups: dict[int, list[str]] = {}
        bootstrap_count = 0
        for station_id in station_ids:
            latest = latest_by_station.get(station_id)
            if latest is None:
                hours = 48
                bootstrap_count += 1
            else:
                gap_hours = (now - latest).total_seconds() / 3600
                hours = max(2, min(48, int(gap_hours) + 2))
            groups.setdefault(hours, []).append(station_id)
        self._paper_weather_bootstrap_station_count = bootstrap_count
        self._paper_weather_incremental_station_count = len(station_ids) - bootstrap_count

        async def fetch_group(ids: list[str], hours: int) -> list[Observation]:
            if not ids:
                return []
            return await self._weather.observations_for_stations(ids, hours=hours)

        results = await asyncio.gather(
            *(fetch_group(ids, hours) for hours, ids in sorted(groups.items()) if ids),
            return_exceptions=True,
        )
        observations: list[Observation] = []
        failures: list[str] = []
        for result in results:
            if isinstance(result, BaseException):
                failures.append(type(result).__name__)
            else:
                observations.extend(result)
        if failures:
            # Successful station groups still update. Cached reports remain
            # available when another chunk has a transient provider failure.
            self._paper_weather_refresh_error = ",".join(sorted(set(failures)))
            logger.warning(
                "Weather refresh partially unavailable: %s",
                self._paper_weather_refresh_error,
            )
        else:
            self._paper_weather_refresh_error = None
        weather_changed, changed_station_ids = self._ingest_weather_observations(observations, now)
        self._weather_refreshed_at = now
        self._paper.last_weather_at = now
        if weather_changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()

    async def _refresh_fast_weather(self, now: datetime) -> None:
        if self._fast_weather is None:
            return
        station_ids = self._priority_observation_station_ids(
            now,
            limit=self._fast_weather.station_limit,
        )
        self._paper_fast_weather_station_count = len(station_ids)
        try:
            observations = await self._fast_weather.latest_observations_for_stations(station_ids)
        except WeatherProviderError as exc:
            self._paper_fast_weather_refresh_error = type(exc).__name__
            logger.warning(
                "Fast METAR refresh unavailable; NOAA remains active: %s",
                type(exc).__name__,
            )
        else:
            self._paper_fast_weather_refresh_error = None
            weather_changed, changed_station_ids = self._ingest_weather_observations(
                observations, now
            )
            if weather_changed:
                self._paper_entry_inputs_revision += 1
                self._paper_pending_entry_station_ids.update(changed_station_ids)
                self._paper_cycle_wakeup.set()
        finally:
            self._fast_weather_refreshed_at = now

    async def _hot_weather_observations(
        self, station_ids: list[str]
    ) -> list[Observation]:
        """Latest priority reports from the fastest source configured.

        tgftp measured 21-87s ahead of the AWC API on the same reports, so the
        most latency-critical loop in the bot reads it first. AWC stays as the
        fallback, so a fast-lane outage costs this loop latency rather than
        stopping it, and deployments without a fast lane keep today's behaviour.
        """

        if self._fast_weather is not None:
            try:
                return await self._fast_weather.latest_observations_for_stations(
                    station_ids
                )
            except WeatherProviderError as exc:
                logger.warning(
                    "Priority METAR refresh degraded to AWC: %s", type(exc).__name__
                )
        return await self._weather.observations_for_stations(station_ids, hours=2)

    _PUBLISH_FRESH_SECONDS = 20 * 60
    _PUBLISH_SAMPLES = 8

    def _learn_publish_minute(self, observation: Observation, now: datetime) -> None:
        """Remember the minute of the hour a fresh report reached us.

        Only a report that is new *and* recent counts: history back-fills carry
        old observation times and would teach the fetch time, not the station's
        publishing rhythm.
        """

        station_id = observation.station_id.upper()
        if not self._is_icao_station(station_id):
            return
        age = (observation.received_at - observation.observed_at).total_seconds()
        if age < 0 or age > self._PUBLISH_FRESH_SECONDS:
            return
        if (now - observation.observed_at).total_seconds() > self._PUBLISH_FRESH_SECONDS:
            return
        minutes = self._publish_minutes.setdefault(
            station_id, deque(maxlen=self._PUBLISH_SAMPLES)
        )
        minutes.append(now.minute + now.second / 60)

    def _seed_publish_minutes(self) -> None:
        """Rebuild the learned rhythm from the restored observation cache."""

        for (station_id, _), observation in sorted(
            self._weather_cache.items(), key=lambda item: item[1].received_at
        ):
            if not self._is_icao_station(station_id.upper()):
                continue
            age = (observation.received_at - observation.observed_at).total_seconds()
            if 0 <= age <= self._PUBLISH_FRESH_SECONDS:
                minutes = self._publish_minutes.setdefault(
                    station_id.upper(), deque(maxlen=self._PUBLISH_SAMPLES)
                )
                received = observation.received_at
                minutes.append(received.minute + received.second / 60)

    def _publish_window_station_ids(self, now: datetime) -> list[str]:
        """Stations about to publish, ordered by how close they are to it.

        A station is "due" when the current minute of the hour sits in the
        window [expected - before, expected + after] of any minute at which
        its recent reports arrived, so one station with two rhythms (:20 and
        :50) is watched around both.
        """

        settings = self._settings
        if not settings.paper_hot_weather_window_enabled:
            return []
        if not self._publish_minutes_seeded:
            self._seed_publish_minutes()
            self._publish_minutes_seeded = True
        current = now.minute + now.second / 60
        before = float(settings.paper_hot_weather_window_before_minutes)
        after = float(settings.paper_hot_weather_window_after_minutes)
        active = set(self._active_observation_station_ids(now))
        due: list[tuple[float, str]] = []
        for station_id, minutes in self._publish_minutes.items():
            if station_id not in active or len(minutes) < settings.paper_hot_weather_window_min_samples:
                continue
            best: float | None = None
            for expected in minutes:
                # Signed distance from the expected minute, folded into (-30, 30].
                delta = (current - expected + 30) % 60 - 30
                if -before <= delta <= after:
                    distance = abs(delta)
                    best = distance if best is None else min(best, distance)
            if best is not None:
                due.append((best, station_id))
        due.sort()
        return [station_id for _, station_id in due]

    async def _refresh_hot_weather(self, now: datetime) -> None:
        """Poll only the highest-priority official stations on the fast loop."""

        station_ids = self._priority_observation_station_ids(now)
        window = [
            station_id
            for station_id in self._publish_window_station_ids(now)
            if station_id not in station_ids
        ][: self._settings.paper_hot_weather_window_max_stations]
        self._paper_hot_weather_window_station_count = len(window)
        station_ids = station_ids + window
        self._paper_hot_weather_station_count = len(station_ids)
        if not station_ids:
            self._hot_weather_refreshed_at = now
            return
        try:
            observations = await self._hot_weather_observations(station_ids)
        except WeatherProviderError as exc:
            self._paper_hot_weather_refresh_error = type(exc).__name__
            logger.warning("Priority METAR refresh unavailable: %s", type(exc).__name__)
        else:
            self._paper_hot_weather_refresh_error = None
            weather_changed, changed_station_ids = self._ingest_weather_observations(
                observations, now
            )
            if weather_changed:
                self._paper_entry_inputs_revision += 1
                self._paper_pending_entry_station_ids.update(changed_station_ids)
                self._paper_cycle_wakeup.set()
        finally:
            self._hot_weather_refreshed_at = now

    def _nws_contractual_specs(
        self, now: datetime
    ) -> list[tuple[str, date, bool]]:
        """Stations whose own market rules name the weather.gov timeseries page.

        api.weather.gov only serves US stations, so international timeseries
        markets go to the Synoptic-backed feed instead. The third element
        carries the market's own "Show Hourly Data" clause: api.weather.gov
        streams the full five-minute ASOS record, and only the scheduled
        reports may settle a market that names the hourly view.
        """

        keys: list[tuple[str, date, bool]] = []
        seen: set[tuple[str, date]] = set()
        for spec in self._read_model.specs.values():
            source = (spec.resolution_source or "").casefold()
            if "weather.gov/wrh/timeseries" not in source:
                continue
            station_id = (spec.station_id or "").upper()
            if not station_id.startswith("K") or spec.local_date is None:
                continue
            if not self._is_market_local_today(spec, now):
                continue
            key = (station_id, spec.local_date)
            if key in seen:
                continue
            seen.add(key)
            keys.append((station_id, spec.local_date, spec.hourly_data_only))
        return keys[: self._settings.nws_max_stations]

    async def _refresh_nws_weather(self, now: datetime) -> None:
        """Refresh the contractual NWS extrema for weather.gov markets."""

        if self._nws_weather is None:
            return
        keys = self._nws_contractual_specs(now)
        self._paper_nws_station_count = len({station for station, _, _ in keys})
        if not keys:
            return
        results = await asyncio.gather(
            *(
                self._nws_weather.observations_for_day(station_id, local_date)
                for station_id, local_date, _ in keys
            ),
            return_exceptions=True,
        )
        failures: list[str] = []
        for (station_id, local_date, hourly_only), result in zip(
            keys, results, strict=True
        ):
            if isinstance(result, BaseException):
                failures.append(f"{station_id}:{type(result).__name__}")
                continue
            spec_timezone = next(
                (
                    spec.timezone
                    for spec in self._read_model.specs.values()
                    if (spec.station_id or "").upper() == station_id
                    and spec.local_date == local_date
                    and spec.timezone
                ),
                None,
            )
            extrema = self._extrema_from_observations(
                result,
                station_id,
                spec_timezone or "UTC",
                local_date,
                hourly_only=hourly_only,
            )
            if extrema is not None:
                self._nws_extrema_cache[(station_id, local_date)] = extrema
            elif hourly_only:
                # Fail closed: the market settles on the hourly view and this
                # station has published no scheduled report for the day yet.
                self._nws_extrema_cache.pop((station_id, local_date), None)
                failures.append(f"{station_id}:no_hourly_rows")
        active = {(station_id, local_date) for station_id, local_date, _ in keys}
        self._nws_extrema_cache = {
            key: value for key, value in self._nws_extrema_cache.items() if key in active
        }
        self._paper_nws_refresh_error = ",".join(sorted(failures)[:10]) or None
        self._paper_nws_last_refresh_at = now

    async def _run_nws_weather(self) -> None:
        """Poll the contractual NWS feed apart from the trading cycle."""

        while True:
            try:
                await self._refresh_nws_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the feed task alive
                self._paper_nws_refresh_error = type(exc).__name__
                logger.warning(
                    "NWS contractual refresh unavailable; METAR remains active: %s",
                    exc,
                )
            await asyncio.sleep(float(self._settings.nws_refresh_seconds))

    def _intl_timeseries_specs(
        self, now: datetime
    ) -> list[tuple[str, date, str, bool]]:
        """Non-US stations whose rules name the weather.gov timeseries page.

        The US ("K") stations stay on api.weather.gov via _nws_contractual_specs;
        everything else here goes to the Synoptic-backed feed that the same page
        actually reads from.
        """

        keys: list[tuple[str, date, str, bool]] = []
        seen: set[tuple[str, date]] = set()
        for spec in self._read_model.specs.values():
            source = (spec.resolution_source or "").casefold()
            if "weather.gov/wrh/timeseries" not in source:
                continue
            station_id = (spec.station_id or "").upper()
            if (
                len(station_id) != 4
                or not station_id.isalpha()
                or station_id.startswith("K")
                or spec.local_date is None
                or not spec.timezone
            ):
                continue
            if not self._is_market_local_today(spec, now):
                continue
            key = (station_id, spec.local_date)
            if key in seen:
                continue
            seen.add(key)
            keys.append(
                (station_id, spec.local_date, spec.timezone, spec.hourly_data_only)
            )
        return keys[: self._settings.weather_gov_timeseries_max_stations]

    def _priority_intl_timeseries_stations(self, now: datetime) -> set[str]:
        """International timeseries stations currently in the hot set.

        These are the ones with an actionable book near their daily extreme, so
        their contractual feed is worth re-reading between full sweeps.
        """

        priority = set(self._priority_observation_station_ids(now))
        return {
            station_id
            for station_id, _, _, _ in self._intl_timeseries_specs(now)
            if station_id in priority
        }

    async def _refresh_intl_timeseries(
        self, now: datetime, *, only_stations: set[str] | None = None
    ) -> None:
        """Refresh contractual extrema for international timeseries markets.

        A full sweep (``only_stations is None``) re-reads every station and
        prunes the cache to the active market set. A priority pass restricts the
        read to the hot stations passed in and leaves the rest of the cache
        untouched, so a live international book confirms on its own contractual
        feed without waiting for the next full sweep.
        """

        if self._weather_gov_timeseries is None:
            return
        keys = self._intl_timeseries_specs(now)
        if only_stations is None:
            self._paper_intl_timeseries_station_count = len(
                {station for station, _, _, _ in keys}
            )
        else:
            keys = [key for key in keys if key[0] in only_stations]
        if not keys:
            if only_stations is None:
                self._intl_timeseries_extrema_cache = {}
                self._paper_intl_timeseries_refresh_error = None
                self._paper_intl_timeseries_last_refresh_at = now
            return
        results = await asyncio.gather(
            *(
                self._weather_gov_timeseries.daily_extrema(
                    station_id=station_id,
                    timezone=timezone,
                    local_date=local_date,
                    hourly_only=hourly_only,
                )
                for station_id, local_date, timezone, hourly_only in keys
            ),
            return_exceptions=True,
        )
        failures: list[str] = []
        for (station_id, local_date, _, _), result in zip(keys, results, strict=True):
            if isinstance(result, BaseException):
                failures.append(f"{station_id}:{type(result).__name__}")
                continue
            self._intl_timeseries_extrema_cache[(station_id, local_date)] = (
                StationExtrema(
                    station_id=station_id,
                    local_date=local_date,
                    maximum_celsius=result.maximum_celsius,
                    minimum_celsius=result.minimum_celsius,
                    latest_received_at=result.fetched_at,
                    latest_observed_at=result.latest_observed_at,
                    latest_provider_received_at=result.fetched_at,
                    latest_source=self._weather_gov_timeseries.name,
                )
            )
        if only_stations is None:
            # Only the full sweep owns cache pruning and the health string; a
            # priority pass touches just its own stations and a transient miss
            # there simply ages out through latest_received_at.
            active = {
                (station_id, local_date)
                for station_id, local_date, _, _ in keys
            }
            self._intl_timeseries_extrema_cache = {
                key: value
                for key, value in self._intl_timeseries_extrema_cache.items()
                if key in active
            }
            self._paper_intl_timeseries_refresh_error = (
                ",".join(sorted(failures)[:10]) or None
            )
        self._paper_intl_timeseries_last_refresh_at = now

    def _hko_market_live(self, now: datetime) -> bool:
        """Whether any Hong Kong Observatory market is live for its local day."""

        return any(
            spec.station_id == HKO_STATION_ID and self._is_market_local_today(spec, now)
            for spec in self._read_model.specs.values()
        )

    async def _refresh_hko_weather(self, now: datetime) -> None:
        if self._hko is None or not self._hko_market_live(now):
            return
        try:
            observations = await self._hko.latest_observations(now)
        except WeatherProviderError as exc:
            self._paper_hko_refresh_error = type(exc).__name__
            logger.warning("Hong Kong Observatory refresh unavailable: %s", exc)
            return
        self._paper_hko_refresh_error = None
        weather_changed, changed_station_ids = self._ingest_weather_observations(
            observations, now
        )
        self._paper_hko_last_refresh_at = now
        if weather_changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()

    def _candidate_forecast(
        self, station_key: tuple[str, date]
    ) -> EnsembleExtremeForecast | None:
        """Open-Meteo while it is fresh; otherwise the NBM fallback.

        Open-Meteo entries survive a failed refresh (quota, outage) for the
        rest of the local day, so "present" is not "usable": an old one used
        to hide a fresh NBM forecast exactly when the fallback was needed.
        """

        open_meteo = self._forecast_cache.get(station_key)
        if open_meteo is not None and self._forecast_is_fresh(open_meteo):
            return open_meteo
        return self._nbm_forecast_cache.get(station_key) or open_meteo

    def _forecast_is_fresh(
        self, forecast: EnsembleExtremeForecast, now: datetime | None = None
    ) -> bool:
        age = ((now or datetime.now(UTC)) - forecast.generated_at).total_seconds()
        return age <= self._settings.paper_forecast_max_age_seconds

    def _nbm_fallback_in_use(self, key: tuple[str, date], now: datetime) -> bool:
        open_meteo = self._forecast_cache.get(key)
        return open_meteo is None or not self._forecast_is_fresh(open_meteo, now)

    async def _run_tgftp_cycle(self) -> None:
        """Tail the whole-world METAR cycle files every second."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_tgftp_cycle(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the fast feed alive
                self._paper_tgftp_cycle_error = type(exc).__name__
                logger.warning("tgftp cycle tail error: %s", type(exc).__name__)
            await asyncio.sleep(float(self._settings.tgftp_cycle_poll_seconds))

    async def _refresh_tgftp_cycle(self, now: datetime) -> None:
        assert self._tgftp_cycle is not None
        station_ids = {
            station_id
            for station_id in self._active_observation_station_ids(now)
            if self._is_icao_station(station_id)
        }
        if not station_ids:
            return
        observations = await self._tgftp_cycle.poll(now, station_ids)
        self._paper_tgftp_cycle_last_poll_at = now
        self._paper_tgftp_cycle_error = self._tgftp_cycle.last_error
        if not observations:
            return
        self._paper_tgftp_cycle_rows += len(observations)
        weather_changed, changed_station_ids = self._ingest_weather_observations(
            observations, now
        )
        if weather_changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()

    async def _run_nbm_forecast(self) -> None:
        """Keep NBM fallback forecasts current apart from the trading cycle."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_nbm(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the fallback task alive
                self._paper_nbm_refresh_error = type(exc).__name__
                logger.warning("NBM forecast loop error: %s", type(exc).__name__)
            await asyncio.sleep(float(self._settings.nbm_rebuild_seconds))

    async def _refresh_nbm(self, now: datetime) -> None:
        """Download a newer NBM cycle when due, then rebuild today's forecasts.

        Rebuilding is pure computation over the held cycle, so it runs every
        loop against the live observed extremes; the download only happens
        when a newer hourly cycle has been published.
        """

        assert self._nbm is not None
        if (
            self._nbm_checked_at is None
            or (now - self._nbm_checked_at).total_seconds()
            >= self._settings.nbm_refresh_seconds
        ):
            self._nbm_checked_at = now
            await self._nbm.refresh(now)
        rebuilt: dict[tuple[str, date], EnsembleExtremeForecast] = {}
        errors: dict[str, str] = {}
        filters = self._contract_row_filters()
        for (station_id, target_date), timezone in self._active_forecast_stations(
            now
        ).items():
            if now.astimezone(ZoneInfo(timezone)).date() != target_date:
                continue
            extrema = self._extrema(
                station_id,
                timezone,
                target_date,
                **filters.get((station_id, target_date), {}),
            )
            if extrema is None or extrema.latest_temperature_celsius is None:
                continue
            guidance = self._nbm.guidance(station_id)
            if guidance is None:
                continue
            try:
                rebuilt[(station_id, target_date)] = self._nbm.forecast(
                    station_id=station_id,
                    timezone=timezone,
                    target_date=target_date,
                    now=now,
                    observed_maximum_celsius=extrema.maximum_celsius,
                    observed_minimum_celsius=extrema.minimum_celsius,
                    latest_temperature_celsius=extrema.latest_temperature_celsius,
                    guidance=guidance,
                )
            except EnsembleForecastError as error:
                errors[station_id] = str(error)
        changed = {
            key
            for key, forecast in rebuilt.items()
            if self._nbm_fallback_in_use(key, now)
            and self._nbm_forecast_cache.get(key) != forecast
        }
        self._nbm_forecast_cache = rebuilt
        if changed:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(
                station_id for station_id, _ in changed
            )
        self._paper_nbm_last_rebuild_at = now
        self._paper_nbm_refresh_error = (
            next(iter(errors.values())) if errors and not rebuilt else None
        )

    async def _run_hko_weather(self) -> None:
        """Poll the Observatory's own CSVs apart from the trading cycle."""

        while True:
            try:
                if self._read_model.markets:
                    await self._refresh_hko_weather(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - keep the independent task alive
                self._paper_hko_refresh_error = type(exc).__name__
                logger.warning("Hong Kong Observatory loop error: %s", type(exc).__name__)
            await asyncio.sleep(float(self._settings.hko_refresh_seconds))

    async def _run_intl_timeseries(self) -> None:
        """Poll the international contractual feed apart from the trading cycle.

        A full sweep every ``weather_gov_timeseries_refresh_seconds`` keeps the
        whole universe current; between sweeps a short tick re-reads only the
        hot international stations so a live book there confirms in ~15s rather
        than waiting up to a full sweep.
        """

        while True:
            now = datetime.now(UTC)
            try:
                full_due = (
                    self._intl_timeseries_full_refreshed_at is None
                    or (
                        now - self._intl_timeseries_full_refreshed_at
                    ).total_seconds()
                    >= self._settings.weather_gov_timeseries_refresh_seconds
                )
                if full_due:
                    await self._refresh_intl_timeseries(now)
                    self._intl_timeseries_full_refreshed_at = now
                else:
                    priority = self._priority_intl_timeseries_stations(now)
                    self._paper_intl_timeseries_priority_station_count = len(priority)
                    if priority:
                        await self._refresh_intl_timeseries(
                            now, only_stations=priority
                        )
            except Exception as exc:  # noqa: BLE001 - keep the feed task alive
                self._paper_intl_timeseries_refresh_error = type(exc).__name__
                logger.warning(
                    "international timeseries refresh unavailable; "
                    "METAR remains active: %s",
                    exc,
                )
            await asyncio.sleep(
                float(
                    self._settings.weather_gov_timeseries_priority_refresh_seconds
                )
            )

    async def _refresh_twc_weather(
        self, now: datetime, station_ids: list[str]
    ) -> None:
        if self._twc_weather is None:
            return
        try:
            observations = await self._twc_weather.latest_observations_for_stations(
                station_ids
            )
        except WeatherProviderError as exc:
            self._paper_twc_weather_refresh_error = type(exc).__name__
            raise

        changed_station_ids: set[str] = set()
        for observation in observations:
            station_id = observation.station_id.upper()
            previous = self._twc_weather_cache.get(station_id)
            if previous is not None and observation.observed_at < previous.observed_at:
                continue
            # A changing CoD validTime with the same rounded temperature is not
            # a new station event. Trigger WU only on a changed observed value.
            if (
                previous is not None
                and observation.temperature_celsius != previous.temperature_celsius
            ):
                changed_station_ids.add(station_id)
            self._twc_weather_cache[station_id] = observation

        if changed_station_ids and self._primary_source_full_refreshed_at is not None:
            retry_until = now + timedelta(
                seconds=self._settings.paper_primary_source_retry_seconds
            )
            for station_id in changed_station_ids:
                self._primary_source_retry_until[station_id] = retry_until
        if changed_station_ids:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()
        self._paper_twc_weather_refresh_error = None
        self._twc_weather_refreshed_at = now

    def _active_primary_source_specs(self, now: datetime) -> dict[tuple[str, date], ResolutionSpec]:
        specs: dict[tuple[str, date], ResolutionSpec] = {}
        for spec in self._read_model.specs.values():
            source = (spec.resolution_source or "").casefold()
            if (
                not self._is_market_local_today(spec, now)
                or not spec.station_id
                or spec.local_date is None
                or not spec.timezone
                or "wunderground.com/history/daily/" not in source
            ):
                continue
            key = (spec.station_id.upper(), spec.local_date)
            specs.setdefault(key, spec)
        return specs

    @staticmethod
    def _record_primary_sample(samples: list[float], value: float) -> None:
        """Keep a bounded, recent window so the averages track current health."""

        samples.append(value)
        if len(samples) > 200:
            del samples[:-200]

    async def _refresh_primary_sources(
        self, now: datetime, *, station_ids: set[str] | None
    ) -> None:
        active = self._active_primary_source_specs(now)
        if station_ids is not None:
            normalized = {station_id.upper() for station_id in station_ids}
            active = {key: spec for key, spec in active.items() if key[0] in normalized}
        self._paper_primary_source_station_count = len(active)
        if not active:
            if station_ids is None:
                self._primary_source_full_refreshed_at = now
            return

        semaphore = asyncio.Semaphore(4)

        async def fetch(
            key: tuple[str, date], spec: ResolutionSpec
        ) -> tuple[tuple[str, date], PrimaryDailyExtrema]:
            assert spec.resolution_source is not None
            assert spec.timezone is not None
            async with semaphore:
                started = perf_counter()
                extrema = await self._primary_weather.daily_extrema(
                    source_url=spec.resolution_source,
                    station_id=key[0],
                    timezone=spec.timezone,
                    local_date=key[1],
                )
                self._record_primary_sample(
                    self._primary_source_fetch_ms, (perf_counter() - started) * 1000
                )
            return key, extrema

        results = await asyncio.gather(
            *(fetch(key, spec) for key, spec in active.items()),
            return_exceptions=True,
        )
        changed_station_ids: set[str] = set()
        failures: list[str] = []
        for key, result in zip(active, results, strict=True):
            station_id, local_date = key
            self._primary_source_last_station_refresh[station_id] = now
            if isinstance(result, BaseException):
                failures.append(f"{station_id}:{type(result).__name__}")
                self._primary_source_retry_until[station_id] = now + timedelta(
                    seconds=self._settings.paper_primary_source_retry_seconds
                )
                continue
            _, primary = result
            marked_at = self._primary_source_marked_at.pop(station_id, None)
            if marked_at is not None:
                self._record_primary_sample(
                    self._primary_source_trigger_delays,
                    (now - marked_at).total_seconds(),
                )
            # How stale the contractual page's own newest row is at fetch time.
            # A large value here is the provider publishing late, which no
            # change on this side can recover.
            self._record_primary_sample(
                self._primary_source_page_lags,
                (primary.fetched_at - primary.latest_observed_at).total_seconds(),
            )
            converted = StationExtrema(
                station_id=station_id,
                local_date=local_date,
                maximum_celsius=primary.maximum_celsius,
                minimum_celsius=primary.minimum_celsius,
                latest_received_at=primary.fetched_at,
                latest_observed_at=primary.latest_observed_at,
                latest_provider_received_at=primary.fetched_at,
                latest_source=self._primary_weather.name,
            )
            previous = self._primary_extrema_cache.get(key)
            self._primary_extrema_cache[key] = converted
            if previous is None or (
                previous.maximum_celsius != converted.maximum_celsius
                or previous.minimum_celsius != converted.minimum_celsius
            ):
                changed_station_ids.add(station_id)

        active_keys = set(self._active_primary_source_specs(now))
        self._primary_extrema_cache = {
            key: value for key, value in self._primary_extrema_cache.items() if key in active_keys
        }
        if station_ids is None:
            self._primary_source_full_refreshed_at = now
        self._paper_primary_source_refresh_error = ",".join(sorted(failures)[:10]) or None
        if len(failures) < len(active):
            self._paper_primary_source_last_success_at = now
        disagreements = 0
        for (station_id, local_date), primary_extrema in self._primary_extrema_cache.items():
            spec = active.get((station_id, local_date))
            if spec is None or spec.timezone is None:
                continue
            secondary_extrema = self._extrema(station_id, spec.timezone, local_date)
            if secondary_extrema is None:
                continue
            tolerance = self._settings.paper_primary_source_max_disagreement_celsius
            if (
                abs(primary_extrema.maximum_celsius - secondary_extrema.maximum_celsius) > tolerance
                or abs(primary_extrema.minimum_celsius - secondary_extrema.minimum_celsius)
                > tolerance
            ):
                disagreements += 1
        self._paper_primary_source_disagreement_count = disagreements
        if changed_station_ids:
            self._paper_entry_inputs_revision += 1
            self._paper_pending_entry_station_ids.update(changed_station_ids)
            self._paper_cycle_wakeup.set()

    @staticmethod
    def _is_icao_station(station_id: str) -> bool:
        """Only four-letter ICAO ids may reach the METAR providers; a single odd
        id (the Observatory's "HKO") makes tgftp reject the whole batch."""

        return (
            len(station_id) == 4
            and station_id.isalpha()
            and station_id not in {"NOAA", "METAR"}
        )

    def _active_observation_station_ids(self, now: datetime) -> list[str]:
        return sorted(
            {
                spec.station_id.upper()
                for spec in self._read_model.specs.values()
                if self._is_market_local_today(spec, now)
                and spec.station_id
                and len(spec.station_id) == 4
                and spec.station_id.isalpha()
                and spec.station_id not in {"NOAA", "METAR"}
            }
        )

    def _priority_observation_station_ids(
        self, now: datetime, *, limit: int | None = None
    ) -> list[str]:
        """Rank a bounded hot set by executable price and city-local timing."""

        maximum = limit or self._settings.paper_hot_weather_station_count
        promoted_until = {
            station_id: expires_at
            for station_id, expires_at in getattr(
                self, "_paper_promoted_station_until", {}
            ).items()
            if expires_at > now
        }
        self._paper_promoted_station_until = promoted_until
        selected = [
            station_id
            for station_id, _ in sorted(
                promoted_until.items(), key=lambda item: item[1], reverse=True
            )[:maximum]
        ]
        # Ensemble pre-positioning: a bounded few stations a fresh forecast is
        # already confident about, but the order book has not priced, join the
        # hot lane so the real sealed reading is picked up faster. Advisory
        # only -- this reorders polling, it touches nothing in the entry path,
        # and paper_forecast_hot_promotion_max_stations keeps it from crowding
        # out stations whose real books are moving.
        forecast_hot: list[str] = []
        forecast_budget = self._settings.paper_forecast_hot_promotion_max_stations
        if self._settings.paper_forecast_hot_promotion_enabled and forecast_budget:
            forecast_hot = [
                station_id
                for station_id in self._forecast_hot_station_ids(now)
                if station_id not in selected
            ][:forecast_budget]
        scores: dict[str, tuple[int, Decimal, Decimal]] = {}
        for candidate in self._paper_candidates.values():
            station_id = (candidate.spec.station_id or "").upper()
            if (
                not station_id
                or not self._is_icao_station(station_id)
                or not self._is_market_local_today(candidate.spec, now)
            ):
                continue
            ask = candidate.book.best_ask
            actionable = int(
                ask is not None
                and self._settings.paper_reference_entry_floor
                <= ask
                <= self._settings.paper_max_entry_price
            )
            local_priority = self._paper._local_time_priority(candidate, now)
            price_distance = (
                -abs(ask - self._settings.paper_reference_target_entry)
                if ask is not None
                else Decimal(-1)
            )
            score = (actionable, local_priority, price_distance)
            previous = scores.get(station_id)
            if previous is None or score > previous:
                scores[station_id] = score
        if not scores:
            fallback = [
                item
                for item in self._active_observation_station_ids(now)
                if item not in selected and item not in forecast_hot
            ]
            return (selected + forecast_hot + fallback)[:maximum]
        ranked = [
            station_id
            for station_id, _ in sorted(
                scores.items(), key=lambda item: item[1], reverse=True
            )
            if station_id not in selected and station_id not in forecast_hot
        ]
        # Order: real recent book moves, then the bounded forecast pre-position,
        # then book-score ranked. forecast_hot is already capped, so book
        # signals always keep the remaining slots.
        return (selected + forecast_hot + ranked)[:maximum]

    def _forecast_hot_station_ids(self, now: datetime) -> list[str]:
        """Stations whose fresh ensemble is already confident about an outcome
        the order book has not priced yet.

        Advisory only: these join the low-latency observation lane so a real
        sealed reading is picked up sooner. Nothing here can authorize an
        entry, and a stale/absent forecast simply contributes no stations.
        """

        threshold = self._settings.paper_forecast_hot_promotion_probability
        min_ask = self._settings.paper_forecast_hot_promotion_min_ask
        max_ask = self._settings.paper_forecast_hot_promotion_max_ask
        max_age = self._settings.paper_forecast_max_age_seconds
        best_confidence: dict[str, Decimal] = {}
        for candidate in self._paper_candidates.values():
            station_id = (candidate.spec.station_id or "").upper()
            if (
                not station_id
                or not self._is_icao_station(station_id)
                or candidate.forecast is None
                or not self._is_market_local_today(candidate.spec, now)
            ):
                continue
            if (
                now - candidate.forecast.generated_at
            ).total_seconds() > max_age:
                continue
            ask = candidate.book.best_ask
            if ask is None or ask < min_ask or ask > max_ask:
                continue
            probability_yes = self._paper._forecast_probability_yes(candidate)
            if probability_yes is None:
                continue
            confidence = max(probability_yes, Decimal(1) - probability_yes)
            if confidence < threshold:
                continue
            if confidence > best_confidence.get(station_id, Decimal(-1)):
                best_confidence[station_id] = confidence
        # Most confident first, so a bounded slice keeps the strongest signals.
        return [
            station_id
            for station_id, _ in sorted(
                best_confidence.items(), key=lambda item: item[1], reverse=True
            )
        ]

    def _promote_actionable_stations(
        self, candidates: list[PaperCandidate], now: datetime
    ) -> None:
        """Move newly actionable books into the low-latency weather lane."""

        promoted_until = getattr(self, "_paper_promoted_station_until", {})
        promotion_deadline = now + timedelta(
            seconds=self._settings.paper_actionable_station_promotion_seconds
        )
        newly_promoted = False
        for candidate in candidates:
            station_id = (candidate.spec.station_id or "").upper()
            ask = candidate.book.best_ask
            spread = candidate.book.spread
            if (
                not station_id
                or not self._is_icao_station(station_id)
                or not self._is_market_local_today(candidate.spec, now)
                or not candidate.book.synchronized
                or ask is None
                or ask < self._settings.paper_reference_entry_floor
                or ask > self._settings.paper_max_entry_price
                or spread is None
                or spread > self._settings.paper_max_entry_spread
            ):
                continue
            previous_deadline = promoted_until.get(station_id)
            if previous_deadline is None or previous_deadline <= now:
                newly_promoted = True
                self._paper_actionable_station_promotions = (
                    getattr(self, "_paper_actionable_station_promotions", 0) + 1
                )
            promoted_until[station_id] = max(
                previous_deadline or promotion_deadline,
                promotion_deadline,
            )
        self._paper_promoted_station_until = promoted_until
        wakeup = getattr(self, "_paper_hot_weather_wakeup", None)
        if newly_promoted and wakeup is not None:
            wakeup.set()

    def _ingest_weather_observations(
        self, observations: Sequence[Observation], now: datetime
    ) -> tuple[bool, set[str]]:
        weather_changed = False
        changed_station_ids: set[str] = set()
        for observation in observations:
            key = (observation.station_id.upper(), observation.observed_at)
            # A repeat of the same report still proves the feed answered just
            # now. Recorded before the equivalence check below, which keeps the
            # first-arrival timestamp intact for first-mover measurement.
            confirmation_key = (key[0], observation.source)
            self._weather_confirmed_at[confirmation_key] = max(
                now, self._weather_confirmed_at.get(confirmation_key, now)
            )
            previous = self._weather_cache.get(key)
            if previous is None:
                self._learn_publish_minute(observation, now)
            # Routine-METAR markets settle on AWC's copy, the only feed that
            # labels METAR vs SPECI. Never let a bare tgftp/CheckWX copy of the
            # same report replace it, and let AWC's copy replace theirs -- keeping
            # the first arrival so first-mover timing is unchanged.
            if previous is not None and previous.source != observation.source:
                awc = AviationWeatherProvider.name
                if previous.source == awc:
                    continue
                if observation.source == awc:
                    self._weather_cache[key] = observation.model_copy(
                        update={
                            "received_at": min(previous.received_at, observation.received_at),
                            "source_first_received_at": observation.received_at,
                        }
                    )
                    weather_changed = True
                    changed_station_ids.add(observation.station_id.upper())
                    continue
            # Preserve the first arrival of an identical report. Alternating
            # CheckWX and NOAA copies must not fabricate a new observation
            # event or reset the first-mover timer.
            equivalent = bool(
                previous is not None
                and previous.temperature_celsius == observation.temperature_celsius
                and previous.raw_report == observation.raw_report
                and previous.report_type == observation.report_type
                and previous.quality_flags == observation.quality_flags
                and previous.corrected == observation.corrected
            )
            if equivalent:
                continue
            meaningful_change = previous is None or any(
                (
                    previous.temperature_original != observation.temperature_original,
                    previous.original_unit != observation.original_unit,
                    previous.temperature_celsius != observation.temperature_celsius,
                    previous.raw_report != observation.raw_report,
                    previous.report_type != observation.report_type,
                    previous.quality_flags != observation.quality_flags,
                    previous.corrected != observation.corrected,
                )
            )
            if meaningful_change:
                self._weather_cache[key] = observation
                weather_changed = True
                changed_station_ids.add(observation.station_id.upper())
        cutoff = now - timedelta(hours=54)
        pruned = {
            key: value for key, value in self._weather_cache.items() if value.observed_at >= cutoff
        }
        if weather_changed or len(pruned) != len(self._weather_cache):
            self._weather_cache_revision = getattr(self, "_weather_cache_revision", 0) + 1
        self._weather_cache = pruned
        if (
            changed_station_ids
            and getattr(self, "_primary_source_full_refreshed_at", None) is not None
        ):
            # Only a station with an active Wunderground-page contract will
            # ever be picked up by _refresh_primary_sources, which filters to
            # that source alone. Marking every changed station regardless left
            # every NOAA-timeseries station (93% of markets, confirmed instead
            # through the METAR itself) parked here permanently: never fetched,
            # never popped, inflating the pending count without meaning
            # anything.
            contractual_station_ids = {
                station_id for station_id, _ in self._active_primary_source_specs(now)
            }
            retry_until = now + timedelta(seconds=self._settings.paper_primary_source_retry_seconds)
            marked_at = getattr(self, "_primary_source_marked_at", None)
            for station_id in changed_station_ids & contractual_station_ids:
                self._primary_source_retry_until[station_id] = retry_until
                # First mark wins: re-marking on a later report would hide how
                # long the original one waited for its confirmation.
                if marked_at is not None:
                    marked_at.setdefault(station_id, now)
        if changed_station_ids and self._race_log is not None:
            try:
                self._observe_race(changed_station_ids, now)
            except Exception as exc:  # noqa: BLE001 - measurement only
                logger.warning("Race log unavailable: %s", type(exc).__name__)
        return weather_changed, changed_station_ids

    def _observe_race(self, station_ids: set[str], now: datetime) -> None:
        """Record the book at the instant a report decides a bin."""

        assert self._race_log is not None
        wanted = {station_id.upper() for station_id in station_ids}
        markets: list[tuple[RaceMarket, ResolutionSpec]] = []
        for market in self._read_model.markets.values():
            spec = self._read_model.specs.get(market.market_id)
            if (
                spec is None
                or (spec.station_id or "").upper() not in wanted
                or not spec.timezone
                or spec.local_date is None
                or not self._is_market_local_today(spec, now)
            ):
                continue
            represented = self._question_parser.parse(market.question)
            tokens = {item.label.casefold(): item.token_id for item in market.outcomes}
            if represented is None or "yes" not in tokens or "no" not in tokens:
                continue
            markets.append(
                (
                    RaceMarket(
                        market_id=market.market_id,
                        question=market.question,
                        station_id=(spec.station_id or "").upper(),
                        represented=represented,
                        yes_token_id=tokens["yes"],
                        no_token_id=tokens["no"],
                        routine_metar_only=spec.routine_metar_only,
                    ),
                    spec,
                )
            )
        specs = {item.market_id: spec for item, spec in markets}

        def blended(item: RaceMarket) -> StationExtrema | None:
            spec = specs[item.market_id]
            assert spec.timezone and spec.local_date
            return self._extrema(item.station_id, spec.timezone, spec.local_date)

        secondary_by_station: dict[str, tuple[StationExtrema, ...]] = {}

        def contract(item: RaceMarket) -> StationExtrema | None:
            spec = specs[item.market_id]
            assert spec.timezone and spec.local_date
            if item.station_id not in secondary_by_station:
                secondary_by_station[item.station_id] = self._secondary_extrema_by_source(
                    item.station_id, spec.timezone, spec.local_date
                )
            return self._contractual_extrema(spec, secondary_by_station[item.station_id])

        self._race_log.observe(
            now,
            (item for item, _ in markets),
            blended,
            contract,
            self._book_cache.get,
        )

    async def _refresh_forecasts(
        self, now: datetime, *, station_ids: set[str] | None = None
    ) -> None:
        """Refresh ensemble forecasts.

        ``station_ids`` limits the download to stations whose market day just
        became requestable (2026-11-23): re-downloading every station each time
        a new local day started roughly doubled the daily weighted calls. A
        partial refresh never resets the scheduled full-refresh clock and never
        drops other stations' cached forecasts.
        """

        refresh_started = perf_counter()
        all_stations = self._active_forecast_stations(now)
        stations = (
            all_stations
            if station_ids is None
            else {
                key: timezone
                for key, timezone in all_stations.items()
                if key[0] in station_ids
            }
        )
        filters = self._contract_row_filters()

        def contract_extrema(
            station_id: str, timezone: str, target_date: date
        ) -> StationExtrema | None:
            day = min(target_date, now.astimezone(ZoneInfo(timezone)).date())
            return self._extrema(
                station_id, timezone, day, **filters.get((station_id, day), {})
            )

        requestable = {
            station_date
            for station_date, timezone in stations.items()
            if (
                extrema := contract_extrema(station_date[0], timezone, station_date[1])
            )
            is not None
            and extrema.latest_temperature_celsius is not None
        }
        # Only running-day keys: a key fetched as "tomorrow" must still count
        # as new when its local day starts, or it keeps yesterday's projection.
        self._forecast_attempted_station_ids.update(
            key
            for key in requestable
            if key[1] == now.astimezone(ZoneInfo(stations[key])).date()
        )
        missing_metadata = sorted(
            {station_id for station_id, _ in requestable} - self._station_metadata_cache.keys()
        )
        if missing_metadata:
            try:
                self._station_metadata_cache.update(
                    await self._weather.station_metadata_for_stations(missing_metadata)
                )
            except Exception as exc:
                logger.warning(
                    "Station metadata batch unavailable for %d stations: %s",
                    len(missing_metadata),
                    type(exc).__name__,
                )

        requests: list[EnsembleForecastRequest] = []
        for (station_id, target_date), timezone in sorted(stations.items()):
            # A tomorrow request still needs today's live reading for the
            # bias term; the provider ignores the observed extremes for it.
            extrema = contract_extrema(station_id, timezone, target_date)
            if extrema is None or extrema.latest_temperature_celsius is None:
                continue
            metadata = self._station_metadata_cache.get(station_id)
            if metadata is None:
                logger.warning(
                    "Station metadata unavailable for %s after batch refresh",
                    station_id,
                )
                continue
            requests.append(
                EnsembleForecastRequest(
                    station=metadata,
                    timezone=timezone,
                    target_date=target_date,
                    now=now,
                    observed_maximum_celsius=extrema.maximum_celsius,
                    observed_minimum_celsius=extrema.minimum_celsius,
                    latest_temperature_celsius=extrema.latest_temperature_celsius,
                )
            )

        if station_ids is None:
            estimate = getattr(self._forecast, "estimated_weighted_calls", None)
            if callable(estimate):
                self._forecast_full_refresh_cost = int(estimate(requests))
        # Five-location batches keep response sizes bounded. The provider parses
        # every coordinate independently, so one bad station no longer triggers
        # paid re-downloads of the valid locations in its batch.
        forecasts = await self._forecast.forecast_extremes_resilient(
            requests,
            batch_size=self._settings.paper_forecast_batch_size,
            max_concurrency=self._settings.paper_forecast_max_concurrency,
        )
        refreshed_forecasts = {
            (forecast.station_id.upper(), forecast.local_date): forecast
            for forecast in forecasts.values()
        }
        forecast_changed = any(
            self._forecast_cache.get(key) != forecast
            for key, forecast in refreshed_forecasts.items()
        )
        self._forecast_cache.update(refreshed_forecasts)
        successes = len(forecasts)
        active_keys = set(all_stations)
        self._forecast_cache = {
            station_date: forecast
            for station_date, forecast in self._forecast_cache.items()
            if station_date in active_keys
        }
        if station_ids is None:
            self._forecast_refreshed_at = now
        if forecast_changed:
            self._paper_entry_inputs_revision += 1
            if self._settings.paper_allow_ensemble_confirmation:
                self._paper_pending_entry_station_ids.update(
                    station_id for station_id, _ in refreshed_forecasts
                )
        if station_ids is None or (requests and not forecasts):
            self._paper_forecast_refresh_error = (
                self._forecast.last_error if requests and not forecasts else None
            )
        self._paper_forecast_refresh_ms = (perf_counter() - refresh_started) * 1000
        logger.info(
            "Ensemble %s refresh prepared %d/%d stations",
            "full" if station_ids is None else "incremental",
            successes,
            len(stations),
        )

    def _forecast_refresh_interval_seconds(self, now: datetime) -> float:
        """Scheduled full-refresh interval, stretched to last the UTC day.

        The configured interval is a floor. When the remaining weighted budget
        cannot pay one full refresh per interval until the provider's UTC
        reset, the interval grows so the budget is spread over the rest of the
        day instead of running out by mid-day (2026-11-23). A tenth of the
        remaining budget is held back for incremental refreshes of stations
        whose market day starts later.
        """

        base = float(self._settings.paper_forecast_refresh_seconds)
        cost = self._forecast_full_refresh_cost
        remaining_of = getattr(self._forecast, "remaining_weighted_calls", None)
        if cost <= 0 or not callable(remaining_of):
            return base
        utc_now = now.astimezone(UTC)
        next_reset = datetime.combine(
            utc_now.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC
        )
        last = self._forecast_refreshed_at or utc_now
        span = max(1.0, (next_reset - last).total_seconds())
        affordable_refreshes = int(remaining_of(now)) * 0.9 / cost
        if affordable_refreshes < 1:
            # Not even one full refresh left: wait for the provider reset.
            return span
        return max(base, span / affordable_refreshes)

    def _contract_row_filters(self) -> dict[tuple[str, date], dict[str, bool]]:
        """Per (station, local day): which rows the markets settle on.

        Forecast members are merged with the day's observed extremes, so those
        extremes must come from the same rows the contract counts: a SPECI or a
        five-minute reading the contract ignores used to push every member past
        a bin the settlement never sees (2026-11-23 review).
        """

        filters: dict[tuple[str, date], dict[str, bool]] = {}
        for spec in self._read_model.specs.values():
            if not spec.station_id or spec.local_date is None:
                continue
            entry = filters.setdefault(
                (spec.station_id.upper(), spec.local_date),
                {"routine_metar": False, "hourly_only": False},
            )
            entry["routine_metar"] |= bool(spec.routine_metar_only)
            entry["hourly_only"] |= bool(spec.hourly_data_only)
        for entry in filters.values():
            if entry["routine_metar"]:
                entry["hourly_only"] = False
        return filters

    def _requestable_forecast_station_ids(self, now: datetime) -> set[tuple[str, date]]:
        filters = self._contract_row_filters()
        return {
            (spec.station_id.upper(), spec.local_date)
            for spec in self._read_model.specs.values()
            if self._is_market_local_today(spec, now)
            and spec.local_date
            and spec.station_id
            and spec.timezone
            and len(spec.station_id) == 4
            and spec.station_id.isalpha()
            and spec.station_id not in {"NOAA", "METAR"}
            and (
                extrema := self._extrema(
                    spec.station_id,
                    spec.timezone,
                    spec.local_date,
                    **filters.get(
                        (spec.station_id.upper(), spec.local_date), {}
                    ),
                )
            )
            is not None
            and extrema.latest_temperature_celsius is not None
        }

    def _active_forecast_stations(self, now: datetime) -> dict[tuple[str, date], str]:
        # Tomorrow's dates are included for the distribution lane, which
        # prices tomorrow's bins the evening before.
        return {
            (spec.station_id.upper(), spec.local_date): spec.timezone
            for spec in self._read_model.specs.values()
            if (self._is_market_local_today(spec, now) or self._is_market_local_tomorrow(spec, now))
            and spec.local_date
            and spec.station_id
            and spec.timezone
            and len(spec.station_id) == 4
            and spec.station_id.isalpha()
            and spec.station_id not in {"NOAA", "METAR"}
        }

    @staticmethod
    def _is_market_local_tomorrow(spec: ResolutionSpec, now: datetime) -> bool:
        if spec.local_date is None or not spec.timezone:
            return False
        try:
            local_date = now.astimezone(ZoneInfo(spec.timezone)).date()
        except (KeyError, ValueError):
            return False
        return spec.local_date == local_date + timedelta(days=1)

    @staticmethod
    def _is_market_local_today(spec: ResolutionSpec, now: datetime) -> bool:
        if spec.local_date is None or not spec.timezone:
            return False
        try:
            local_date = now.astimezone(ZoneInfo(spec.timezone)).date()
        except (KeyError, ValueError):
            return False
        return spec.local_date == local_date

    def _weather_rows_for_station(self, station_id: str) -> list[Observation]:
        """Observations for one station, indexed so `_extrema` need not scan the
        whole cache. Rebuilt only when `_weather_cache_revision` moves."""

        revision = getattr(self, "_weather_cache_revision", 0)
        if getattr(self, "_weather_cache_index_revision", None) != revision:
            index: dict[str, list[Observation]] = {}
            for (cached_station, _), item in self._weather_cache.items():
                index.setdefault(cached_station, []).append(item)
            self._weather_cache_by_station = index
            self._weather_cache_index_revision = revision
        return self._weather_cache_by_station.get(station_id, [])

    def _extrema(
        self,
        station_id: str,
        timezone: str,
        target_date: date,
        *,
        hourly_only: bool = False,
        routine_metar: bool = False,
    ) -> StationExtrema | None:
        revision = getattr(self, "_weather_cache_revision", 0)
        if getattr(self, "_extrema_memo_revision", None) != revision:
            self._extrema_memo = {}
            self._extrema_memo_revision = revision
        memo_key = (station_id, timezone, target_date, hourly_only, routine_metar)
        cached = self._extrema_memo.get(memo_key, _MISSING)
        if cached is not _MISSING:
            return cached  # type: ignore[return-value]
        result = self._compute_extrema(
            station_id,
            timezone,
            target_date,
            hourly_only=hourly_only,
            routine_metar=routine_metar,
        )
        self._extrema_memo[memo_key] = result
        return result

    def _compute_extrema(
        self,
        station_id: str,
        timezone: str,
        target_date: date,
        *,
        hourly_only: bool = False,
        routine_metar: bool = False,
    ) -> StationExtrema | None:
        """Blend every cached provider's rows for one local day.

        ``hourly_only`` keeps only rows flagged as official reports
        (METAR/SPECI text, or an api.weather.gov row carrying one), the way
        the contractual feed is already filtered for markets that settle on
        the resolution page's "Show Hourly Data" view. Without it the
        five-minute synoptic readings in the same cache set the day's extreme
        (KLGA 2026-09-12: 19C from a 06:10Z sensor row while every METAR of
        the day read 19.4C), and the zero-tolerance primary/secondary check
        then vetoed the market for hours over a difference the contract
        itself never sees. A feed that cannot tell (``hourly_report`` None)
        is dropped, and a day with no official row yet yields nothing.
        """

        timezone_info = ZoneInfo(timezone)
        day_rows = [
            item
            for item in self._weather_rows_for_station(station_id)
            if item.observed_at.astimezone(timezone_info).date() == target_date
        ]
        if routine_metar:
            rows = self._routine_metar_rows(day_rows)
        elif hourly_only:
            rows = [item for item in day_rows if item.hourly_report is True]
        else:
            rows = day_rows
        if not rows:
            return None
        # For routine METAR contracts both value and provenance come from AWC.
        # Legacy hourly-view markets still use the newest row for current
        # temperature and general observation freshness. The
        # temperature right now is a physical fact regardless of which rows
        # settle the market, and judging an hourly-view market's staleness by
        # its once-an-hour METAR alone made every US station read "stale"
        # for the last minutes of each hour while five-minute rows sat in the
        # same cache (2026-09-13: weather_data_stale on Miami/Austin/Houston
        # at 66 minutes, with synoptic rows a few minutes old).
        latest = max(rows if routine_metar else day_rows, key=lambda item: item.observed_at)
        return StationExtrema(
            station_id=station_id,
            local_date=rows[0].observed_at.astimezone(timezone_info).date(),
            maximum_celsius=max(item.temperature_celsius for item in rows),
            minimum_celsius=min(item.temperature_celsius for item in rows),
            latest_temperature_celsius=latest.temperature_celsius,
            latest_received_at=(
                latest.received_at if routine_metar else max(item.received_at for item in day_rows)
            ),
            latest_observed_at=latest.observed_at,
            latest_provider_received_at=latest.provider_received_at,
            latest_source=latest.source,
            freshness_observed_at=max(item.observed_at for item in day_rows),
        )

    def _routine_metar_rows(self, rows: Sequence[Observation]) -> list[Observation]:
        """The rows a routine-METAR market settles on, at their contract value.

        Only the Aviation Weather Center feed labels every report METAR or
        SPECI (``metarType``); tgftp and CheckWX serve bare text, where an
        unlabelled SPECI is indistinguishable from a routine report. The rule
        excludes SPECI, so only AWC rows may count, re-read from their raw
        text: the T-group remark in tenths, else the whole-degree body group.
        """

        out: list[Observation] = []
        for item in rows:
            if item.source != AviationWeatherProvider.name:
                continue
            if (item.report_type or "").strip().upper() != "METAR":
                continue
            temperature = routine_metar_temperature(item.raw_report, item.report_type)
            if temperature is None:
                continue
            out.append(item.model_copy(update={
                "temperature_celsius": temperature,
                "received_at": item.source_first_received_at or item.received_at,
            }))
        return out

    def _contractual_extrema(
        self, spec: ResolutionSpec, secondary: tuple[StationExtrema, ...]
    ) -> StationExtrema | None:
        """Resolve the contractual observation named by this market's own rules.

        Weather Underground governs only the markets whose rules point at its
        Daily Observations table. NOAA timeseries markets are governed by the
        NOAA station feed, so demanding a Wunderground row for them withheld
        confirmation that the contract never asked for.
        """

        station_id = (spec.station_id or "").upper()
        if not station_id or spec.local_date is None:
            return None
        source = (spec.resolution_source or "").casefold()
        if spec.routine_metar_only:
            if "aviationweather.gov" not in source:
                return None  # the wording and the named source disagree
            assert spec.timezone is not None
            extrema = self._extrema(
                station_id, spec.timezone, spec.local_date, routine_metar=True
            )
            if extrema is None:
                return None
            return replace(
                extrema,
                latest_confirmed_at=self._weather_confirmed_at.get(
                    (station_id, AviationWeatherProvider.name)
                ),
            )
        if station_id == HKO_STATION_ID and "weather.gov.hk" in source:
            # The Observatory's own instrument is the contract; its open-data
            # rows (already floored to the contract's bins) are the only source.
            return next(
                (
                    extrema
                    for extrema in secondary
                    if extrema.latest_source == HkoObservationProvider.name
                ),
                None,
            )
        if "wunderground.com/history/daily/" in source:
            return self._primary_extrema_cache.get((station_id, spec.local_date))
        if "weather.gov/wrh/timeseries" not in source:
            return None
        # api.weather.gov is the feed behind the very page these rules name, and
        # it publishes about every five minutes rather than every half hour, so
        # prefer it whenever it covers this station (US "K" stations only).
        nws = self._nws_extrema_cache.get((station_id, spec.local_date))
        if nws is not None:
            return nws
        # Non-US stations: the same weather.gov timeseries page is served by
        # Synoptic's stations/timeseries endpoint, which this feed reads with
        # weather.gov's own public token. Only METAR remains as the last resort.
        intl = self._intl_timeseries_extrema_cache.get((station_id, spec.local_date))
        if intl is not None:
            return intl
        if spec.hourly_data_only or self._settings.paper_require_contractual_seal:
            # This market settles on the resolution page's hourly view. The
            # shared METAR cache below is not filtered that way, so falling
            # back to it would hand the engine an extreme the contract does
            # not recognise -- exactly the Austin 2026-08-31 case, where the
            # five-minute stream read 100F while the hourly view never left
            # 99F. Withhold instead: no contractual extrema, no entry.
            return None
        return next(
            (
                extrema
                for extrema in secondary
                if extrema.latest_source == self._weather.name
            ),
            None,
        )

    def _stations_without_contractual_extrema(self, now: datetime) -> list[str]:
        """Stations with a market live today that still resolve to no extrema.

        Such a station can never seal monotonically, so all of its markets are
        ranked and refused for missing confirmation on every cycle. The per-feed
        counters hide this: a station whose fetch raised looks exactly like one
        that has no market today, and a cache size only says how many succeeded,
        never which ones did not. KMIA spent 2026-09-01 in this state behind a
        single QC-rejected row and nothing in /healthz named it.
        """

        secondary_by_station: dict[tuple[str, date], tuple[StationExtrema, ...]] = {}
        blind: set[str] = set()
        for spec in self._read_model.specs.values():
            station_id = (spec.station_id or "").upper()
            if not station_id or spec.local_date is None:
                continue
            if not self._is_market_local_today(spec, now):
                continue
            key = (station_id, spec.local_date)
            if key not in secondary_by_station:
                secondary_by_station[key] = self._secondary_extrema_by_source(
                    station_id, spec.timezone or "UTC", spec.local_date
                )
            if self._contractual_extrema(spec, secondary_by_station[key]) is None:
                blind.add(station_id)
        return sorted(blind)

    def _extrema_from_observations(
        self,
        observations: Sequence[Observation],
        station_id: str,
        timezone: str,
        target_date: date,
        *,
        hourly_only: bool = False,
    ) -> StationExtrema | None:
        """Collapse one provider's rows for a local day into a single extrema.

        ``hourly_only`` honours a market that settles on the resolution page's
        "Show Hourly Data" view: the five-minute interim rows are dropped, and
        a day with no scheduled report yet yields nothing rather than an
        extreme the contract would never recognise.
        """

        timezone_info = ZoneInfo(timezone)
        normalized_station = station_id.upper()
        rows = [
            observation
            for observation in observations
            if observation.station_id.upper() == normalized_station
            and observation.observed_at.astimezone(timezone_info).date() == target_date
            and (not hourly_only or observation.hourly_report is True)
        ]
        if not rows:
            return None
        latest = max(rows, key=lambda item: item.observed_at)
        return StationExtrema(
            station_id=normalized_station,
            local_date=target_date,
            maximum_celsius=max(item.temperature_celsius for item in rows),
            minimum_celsius=min(item.temperature_celsius for item in rows),
            latest_temperature_celsius=latest.temperature_celsius,
            latest_received_at=latest.received_at,
            latest_observed_at=latest.observed_at,
            latest_provider_received_at=latest.provider_received_at,
            latest_source=latest.source,
        )

    def _secondary_extrema_by_source(
        self, station_id: str, timezone: str, target_date: date
    ) -> tuple[StationExtrema, ...]:
        """Return independent extrema without blending providers together."""

        timezone_info = ZoneInfo(timezone)
        normalized_station = station_id.upper()
        grouped: dict[str, list[Observation]] = {}
        for (cached_station, _), observation in self._weather_cache.items():
            if (
                cached_station.upper() != normalized_station
                or observation.observed_at.astimezone(timezone_info).date() != target_date
            ):
                continue
            grouped.setdefault(observation.source, []).append(observation)

        extrema: list[StationExtrema] = []
        for source, rows in grouped.items():
            latest = max(rows, key=lambda item: item.observed_at)
            extrema.append(
                StationExtrema(
                    station_id=normalized_station,
                    local_date=target_date,
                    maximum_celsius=max(item.temperature_celsius for item in rows),
                    minimum_celsius=min(item.temperature_celsius for item in rows),
                    latest_temperature_celsius=latest.temperature_celsius,
                    # Equivalent reports keep their first receipt in the cache,
                    # so this proves when the process first learned the update.
                    latest_received_at=latest.received_at,
                    latest_observed_at=latest.observed_at,
                    latest_provider_received_at=latest.provider_received_at,
                    latest_source=source,
                    latest_confirmed_at=self._weather_confirmed_at.get((normalized_station, source)),
                )
            )

        twc = self._twc_weather_cache.get(normalized_station)
        if (
            twc is not None
            and twc.observed_at.astimezone(timezone_info).date() == target_date
        ):
            extrema.append(
                StationExtrema(
                    station_id=normalized_station,
                    local_date=target_date,
                    maximum_celsius=twc.temperature_celsius,
                    minimum_celsius=twc.temperature_celsius,
                    latest_temperature_celsius=twc.temperature_celsius,
                    latest_received_at=twc.received_at,
                    latest_observed_at=twc.observed_at,
                    latest_provider_received_at=twc.provider_received_at,
                    latest_source=twc.source,
                )
            )
        return tuple(sorted(extrema, key=lambda item: item.latest_source or ""))

    def _cached_position_observation_text(
        self, position: PaperPosition, now: datetime
    ) -> tuple[str, ...]:
        """Render cached weather evidence without refreshing any provider.

        Telegram commands must remain read-only: this helper only consults the
        in-memory observation cache populated by the normal weather cycle. A
        missing or stale cache entry is reported to the user instead of
        triggering an Open-Meteo/NOAA request from the command handler.
        """

        spec = self._read_model.specs.get(position.market_id)
        if spec is None or not spec.station_id or not spec.timezone or spec.local_date is None:
            return ("🌡 <i>Sin dato en caché</i>",)

        extrema = self._extrema(spec.station_id, spec.timezone, spec.local_date)
        if extrema is None:
            return ("🌡 <i>Sin dato en caché</i>",)

        # Resolution rules can omit the display unit. The market question is
        # the authoritative representation for Telegram (e.g. 90-91°F), so
        # prefer the parsed question and only fall back to the spec/default.
        represented = self._question_parser.parse(position.title)
        unit = (
            represented.unit if represented is not None and represented.unit else (spec.unit or "C")
        ).upper()
        maximum = celsius_to_unit(extrema.maximum_celsius, unit)
        observation_timestamp = extrema.latest_observed_at or extrema.latest_received_at
        age = max(0.0, (now - observation_timestamp).total_seconds())
        # The running extreme and the latest reading are the same value far
        # more often than not (the day's peak simply *is* the last report),
        # so showing both every time repeated the same number twice for no
        # reason. The reading is the headline number; the peak-so-far note
        # returns only once it has actually pulled away from it.
        if extrema.latest_temperature_celsius is not None:
            reading = celsius_to_unit(extrema.latest_temperature_celsius, unit)
            peak_note = (
                f" · pico del día <code>{maximum:.1f}°{_telegram_text(unit)}</code>"
                if extrema.latest_temperature_celsius != extrema.maximum_celsius
                else ""
            )
        else:
            reading = maximum
            peak_note = ""
        return (
            f"🌡 <code>{reading:.1f}°{_telegram_text(unit)}</code> ahora"
            f" · hace <code>{_short_duration(age)}</code>"
            f" ({_telegram_text(extrema.station_id)}){peak_note}",
        )

    async def _restore_distribution(self) -> None:
        if self._distribution is None or self._distribution_store is None:
            return
        try:
            payload = await self._distribution_store.load()
        except (OSError, TypeError, ValueError):
            logger.exception("Distribution lane checkpoint is invalid; starting fresh")
            return
        if payload:
            self._distribution.ledger = DistLedger.restore(payload, self._settings.distribution_budget)
            logger.info(
                "Distribution lane restored: %d open positions, %d trades",
                len(self._distribution.ledger.positions),
                len(self._distribution.ledger.trades),
            )

    async def _save_distribution(self) -> None:
        if self._distribution is None or self._distribution_store is None:
            return
        try:
            await self._distribution_store.save(
                {**self._distribution.ledger.snapshot(), "checkpointed_at": datetime.now(UTC).isoformat()}
            )
        except OSError:
            logger.exception("Distribution lane checkpoint write failed")

    def _distribution_markets(self, now: datetime) -> list[BinMarket]:
        """Every Yes-token bin of today's and tomorrow's temperature events."""

        out: list[BinMarket] = []
        for market in self._read_model.markets.values():
            spec = self._read_model.specs.get(market.market_id)
            if spec is None or not spec.station_id or not spec.timezone or spec.local_date is None:
                continue
            if not (self._is_market_local_today(spec, now) or self._is_market_local_tomorrow(spec, now)):
                continue
            represented = self._question_parser.parse(market.question)
            if represented is None:
                continue
            yes = next((o for o in market.outcomes if o.label.casefold() == "yes"), None)
            if yes is None or not market.condition_id:
                continue
            register_station_zone(spec.station_id.upper(), spec.timezone)
            out.append(
                BinMarket(
                    market_id=market.market_id,
                    condition_id=market.condition_id,
                    token_id=yes.token_id,
                    title=market.question,
                    city=spec.city or "",
                    station_id=spec.station_id.upper(),
                    timezone=spec.timezone,
                    local_date=spec.local_date,
                    represented=represented,
                )
            )
        return out

    async def _refresh_station_bias(self, now: datetime) -> None:
        """Observed daily extreme minus raw ensemble median, per station, over
        the last complete local days -- the amount a station runs hotter or
        colder than the grid, which tomorrow's projection must include."""

        assert self._distribution is not None
        days = self._settings.distribution_station_bias_days
        if days <= 0:
            return
        cap = self._settings.distribution_station_bias_max_celsius
        timezones: dict[str, str] = {}
        for spec in self._read_model.specs.values():
            sid = (spec.station_id or "").upper()
            if sid and spec.timezone and sid not in timezones:
                timezones[sid] = spec.timezone
        learned = 0
        for station_id, recent in list(self._recent_extremes_cache.items()):
            metadata = self._station_metadata_cache.get(station_id)
            if metadata is None or not recent:
                continue
            try:
                past = await self._forecast.past_member_extremes(
                    station=metadata, timezone=timezones.get(station_id, "UTC"), past_days=days
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Station bias: ensemble archive unavailable for %s: %s", station_id, type(exc).__name__)
                continue
            max_errors: list[Decimal] = []
            min_errors: list[Decimal] = []
            for local_date, observed_max, observed_min in recent:
                members = past.get(local_date)
                if not members:
                    continue
                maxima, minima = members
                max_errors.append(observed_max - sorted(maxima)[len(maxima) // 2])
                min_errors.append(observed_min - sorted(minima)[len(minima) // 2])
            if len(max_errors) >= 3:
                bias_max = max(-cap, min(cap, sum(max_errors) / len(max_errors)))
                bias_min = max(-cap, min(cap, sum(min_errors) / len(min_errors)))
                self._distribution.station_bias[station_id] = (bias_max, bias_min)
                learned += 1
            await asyncio.sleep(0.2)
        self._distribution_bias_refreshed_at = now
        logger.info("Station bias learned for %d stations", learned)

    async def _run_distribution(self) -> None:
        assert self._distribution is not None
        cycles = 0
        self._distribution_bias_refreshed_at: datetime | None = None
        while True:
            try:
                now = datetime.now(UTC)
                if self._recent_extremes_cache and (
                    self._distribution_bias_refreshed_at is None
                    or (now - self._distribution_bias_refreshed_at).total_seconds() > 6 * 3600
                ):
                    await self._refresh_station_bias(now)
                markets = self._distribution_markets(now)
                stats = await self._distribution.cycle(
                    now,
                    markets,
                    lambda station, day: self._forecast_cache.get((station, day)),
                    lambda station, tz, day: self._extrema(station, tz, day),
                )
                cycles += 1
                if cycles % 10 == 0:
                    await self._distribution.settle_resolved(now)
                if stats["entered"] or stats["exited"] or cycles % 5 == 0:
                    await self._save_distribution()
                self._distribution.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the lane alive
                self._distribution.last_error = type(exc).__name__
                logger.exception("Distribution lane cycle failed")
            await asyncio.sleep(float(self._settings.distribution_poll_seconds))

    def distribution_snapshot(self) -> dict[str, object]:
        if self._distribution is None:
            return {"enabled": False}
        return {"enabled": True, **self._distribution.metrics(), **self._distribution.ledger.snapshot()}

    def mirror_snapshot(self) -> dict[str, object]:
        return {"enabled": False}

    async def _restore_weather_cache(self, now: datetime) -> None:
        """Reload the observation history snapshot written by the previous run.

        Rows are re-validated as `Observation` and subjected to the same 54h
        `observed_at` cutoff `_ingest_weather_observations` enforces, so a
        stale or hand-edited file can only ever contribute rows the live feeds
        would have kept anyway. `received_at` is preserved as recorded: a
        restored row is old news, and must never look like a fresh first-mover
        arrival to the engine.
        """

        if self._weather_cache_store is None:
            return
        try:
            payload = await self._weather_cache_store.load()
        except (OSError, TypeError, ValueError):
            logger.exception("Weather observation cache snapshot is invalid; ignoring it")
            return
        if not payload:
            return
        raw_rows = payload.get("observations")
        if not isinstance(raw_rows, list):
            logger.warning("Weather observation cache snapshot has no observation list")
            return
        cutoff = now - timedelta(hours=54)
        restored = 0
        for raw in raw_rows:
            try:
                observation = Observation.model_validate(raw)
            except (TypeError, ValueError):
                continue
            if observation.observed_at < cutoff:
                continue
            key = (observation.station_id.upper(), observation.observed_at)
            if key in self._weather_cache:
                continue
            self._weather_cache[key] = observation
            restored += 1
        if restored:
            self._weather_cache_revision = getattr(self, "_weather_cache_revision", 0) + 1
        self._weather_cache_restored_count = restored
        # Everything on disk is already in memory; the next save only happens
        # once a live feed changes something.
        self._weather_cache_saved_revision = self._weather_cache_revision
        logger.info(
            "Restored %d of %d cached observations from %s",
            restored,
            len(raw_rows),
            str(payload.get("checkpointed_at")),
        )

    async def _save_weather_cache(self, *, force: bool = False) -> None:
        if self._weather_cache_store is None:
            return
        revision = getattr(self, "_weather_cache_revision", 0)
        if not force and revision == self._weather_cache_saved_revision:
            return
        # Serialising a few thousand pydantic rows takes tens of milliseconds;
        # keep it off the trading loop.
        rows = list(self._weather_cache.values())

        def _dump() -> dict[str, object]:
            return {
                "checkpointed_at": datetime.now(UTC).isoformat(),
                "observations": [row.model_dump(mode="json") for row in rows],
            }

        try:
            payload = await asyncio.to_thread(_dump)
            await self._weather_cache_store.save(payload)
        except OSError:
            logger.exception("Weather observation cache snapshot write failed")
            return
        self._weather_cache_saved_revision = revision
        self._weather_cache_last_saved_at = datetime.now(UTC)

    async def _run_weather_cache_checkpoint(self) -> None:
        interval = float(self._settings.weather_cache_checkpoint_seconds)
        while True:
            await asyncio.sleep(interval)
            try:
                await self._save_weather_cache()
            except asyncio.CancelledError:
                raise
            except Exception:  # keep the snapshot task alive
                logger.exception("Weather observation cache snapshot failed")

    async def _restore_paper(self) -> None:
        try:
            payload = await self._paper_checkpoint.load()
        except (OSError, TypeError, ValueError):
            self._paper_restore_error = "invalid_local_checkpoint"
            logger.exception("Local paper checkpoint is invalid")
            return
        if payload is None:
            if self._paper_checkpoint.has_backup():
                self._paper_restore_error = "missing_local_checkpoint_with_backup"
                logger.error("Local paper checkpoint missing while a previous snapshot exists")
                return
            try:
                payload = await self._paper_repository.load()
            except Exception as exc:
                self._paper_persistence_error = type(exc).__name__
                self._paper_restore_error = "paper_database_restore_unavailable"
                logger.warning(
                    "Paper database restore unavailable: %s",
                    type(exc).__name__,
                )
        if payload is None:
            return
        try:
            raw_orders = payload.get("orders", [])
            raw_positions = payload.get("positions", [])
            raw_closed = payload.get("closed_trades", [])
            if (
                not isinstance(raw_orders, list)
                or not isinstance(raw_positions, list)
                or not isinstance(raw_closed, list)
            ):
                raise TypeError("Paper aggregate collections must be lists")
            cash = Decimal(str(payload["cash"]))
            previous = self._settings.paper_bankroll_top_up_from
            contribution = Decimal(0)
            if previous is not None:
                account = payload.get("account")
                if not isinstance(account, dict):
                    raise ValueError("Missing paper account for capital adjustment")
                starting = Decimal(str(account["starting_bankroll"]))
                target = self._settings.paper_bankroll
                if starting != target:
                    if starting != previous or target <= starting:
                        raise ValueError("Unexpected starting paper capital")
                    contribution = target - starting
            analytics = payload.get("analytics")
            self._paper.restore(
                cash=cash + contribution,
                realized_pnl=Decimal(str(payload["realized_pnl"])),
                metrics_realized_baseline=Decimal(
                    str(payload.get("metrics_realized_baseline", "0"))
                ),
                high_water_realized_profit=Decimal(str(payload["high_water_realized_profit"])),
                wins=int(str(payload["wins"])),
                losses=int(str(payload["losses"])),
                fills_today=int(str(payload.get("fills_today", 0))),
                sizing_level=int(str(payload.get("sizing_level", 0))),
                sizing_consecutive_wins=int(str(payload.get("sizing_consecutive_wins", 0))),
                orders=[PaperOrder.model_validate(item) for item in raw_orders],
                positions=[PaperPosition.model_validate(item) for item in raw_positions],
                closed_trades=[PaperClosedTrade.model_validate(item) for item in raw_closed],
                analytics=analytics if isinstance(analytics, dict) else None,
            )
            self._forecast.restore_usage(payload.get("forecast_usage"))
            if contribution:
                # Save the new basis before accepting entries, even on a quiet
                # day. Preserve the original orders, history and usage data.
                await self._save_local_paper_checkpoint({
                    **payload,
                    "cash": str(self._paper.cash),
                    "account": self._paper.account().model_dump(mode="json"),
                })
        except (ArithmeticError, KeyError, TypeError, ValueError):
            self._paper_restore_error = "invalid_paper_state"
            logger.exception("Stored paper state is invalid")

    def _paper_entry_block_reason(self) -> str | None:
        if self._paper_restore_error is not None:
            return "paper_restore_unhealthy"
        if self._paper_checkpoint_error is not None:
            return "paper_local_checkpoint_unhealthy"
        return "operator_paused" if self._paper_entries_paused else None

    def _paper_persistence_batch(
        self,
        new_signals: Sequence[PaperSignal],
        *,
        include_state: bool,
    ) -> _PaperPersistenceBatch | None:
        if not include_state and not new_signals:
            return None
        orders = list(self._paper.orders.values()) if include_state else []
        positions = list(self._paper.positions.values()) if include_state else []
        closed = self._paper.closed_trades if include_state else []
        state: dict[str, object] | None = None
        mirror_state_to_db = False
        if include_state:
            state = self._paper_checkpoint_payload(orders, positions, closed)
            mirror_state_to_db = self._state_db_backup_due()
        entry_fills: list[dict[str, object]] = [
            {
                "id": f"entry-{item.order_id}",
                "payload": {
                    "order_id": item.order_id,
                    "market_id": item.market_id,
                    "token_id": item.token_id,
                    "side": item.side,
                    "price": str(item.limit_price),
                    "filled_shares": str(item.original_shares - item.remaining_shares),
                    "paper": True,
                },
            }
            for item in orders
            if item.original_shares > item.remaining_shares
        ]
        exit_fills: list[dict[str, object]] = [
            {"id": item.trade_id, "payload": item.model_dump(mode="json")}
            for item in closed[-1000:]
        ]
        entry_fills = self._changed_audit_records("fills", entry_fills)
        exit_fills = self._changed_audit_records("fills", exit_fills)
        latest_signal_records = tuple(
            {
                "id": f"paper-latest-{item.token_id}",
                "payload": item.model_dump(mode="json"),
            }
            for item in new_signals
        )
        actionable_floor = min(
            self._settings.paper_reference_entry_floor,
            self._settings.paper_ensemble_entry_floor,
            self._settings.paper_monotonic_entry_floor,
        )
        actionable_signal_events = tuple(
            {
                "id": f"paper-event-{item.signal_id}",
                "payload": {
                    **item.model_dump(mode="json"),
                    "audit_kind": "actionable_transition",
                },
            }
            for item in new_signals
            if self._settings.paper_store_actionable_signal_events
            and (
                item.allowed
                or actionable_floor <= item.ask_price <= self._settings.paper_max_entry_price
            )
        )
        return _PaperPersistenceBatch(
            state=state,
            # Latest-state rows remain bounded. Only actionable price-band
            # transitions receive immutable IDs, and those are pruned after the
            # configured short retention window.
            signals=(*latest_signal_records, *actionable_signal_events),
            orders=tuple(
                self._changed_audit_records(
                    "orders",
                    [
                        {"id": item.order_id, "payload": item.model_dump(mode="json")}
                        for item in orders
                    ],
                )
            ),
            positions=tuple(
                {"id": item.position_id, "payload": item.model_dump(mode="json")}
                for item in positions
            ),
            fills=(*entry_fills, *exit_fills),
            mirror_state_to_db=mirror_state_to_db,
        )

    def _state_db_backup_due(self) -> bool:
        """Whether the 2.78MB aggregate blob is due for its database mirror."""

        interval = self._settings.paper_state_db_backup_seconds
        if interval <= 0:
            return True
        last = self._paper_state_db_backup_at
        if last is None:
            return True
        return (datetime.now(UTC) - last).total_seconds() >= interval

    def _changed_audit_records(
        self, table: str, records: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        """Drop records the audit database already holds unchanged.

        A terminal order never changes again, so re-sending it only refreshes
        its `recorded_at` and blocks the retention window from ever pruning it.
        """

        return [
            record
            for record in records
            if self._persisted_audit_fingerprints.get(f"{table}:{record['id']}")
            != self._audit_fingerprint(record["payload"])
        ]

    @staticmethod
    def _audit_fingerprint(payload: object) -> int:
        return hash(json.dumps(payload, sort_keys=True, default=str))

    def _remember_persisted_audit_records(self, batch: _PaperPersistenceBatch) -> None:
        """Record what a *successful* save wrote, so it is not written again."""

        if batch.state is not None and batch.mirror_state_to_db:
            self._paper_state_db_backup_at = datetime.now(UTC)
        for table, records in (
            ("orders", batch.orders),
            ("fills", batch.fills),
        ):
            for record in records:
                key = f"{table}:{record['id']}"
                self._persisted_audit_fingerprints[key] = self._audit_fingerprint(
                    record["payload"]
                )

    def _paper_checkpoint_payload(
        self,
        orders: Sequence[PaperOrder] | None = None,
        positions: Sequence[PaperPosition] | None = None,
        closed: Sequence[PaperClosedTrade] | None = None,
    ) -> dict[str, object]:
        orders = tuple(self._paper.orders.values()) if orders is None else tuple(orders)
        positions = tuple(self._paper.positions.values()) if positions is None else tuple(positions)
        closed = tuple(self._paper.closed_trades) if closed is None else tuple(closed)
        return {
            "cash": str(self._paper.cash),
            "realized_pnl": str(self._paper.realized_pnl),
            "metrics_realized_baseline": str(self._paper.metrics_realized_baseline),
            "high_water_realized_profit": str(self._paper.high_water_realized_profit),
            "wins": self._paper.wins,
            "losses": self._paper.losses,
            "fills_today": self._paper.fills_today,
            "sizing_level": self._paper.sizing_level,
            "sizing_consecutive_wins": self._paper.sizing_consecutive_wins,
            "account": self._paper.account().model_dump(mode="json"),
            "analytics": self._paper.analytics.snapshot(),
            "forecast_usage": self._forecast.usage_snapshot(),
            "orders": [item.model_dump(mode="json") for item in orders],
            "positions": [item.model_dump(mode="json") for item in positions],
            "closed_trades": [item.model_dump(mode="json") for item in closed[-1000:]],
        }

    async def _persist_forecast_usage_checkpoint(self) -> None:
        """Persist the usage guard even when no trade changes portfolio state."""

        async with self._paper_lock:
            payload = self._paper_checkpoint_payload()
        await self._save_local_paper_checkpoint(payload)

    async def _save_local_paper_checkpoint(self, payload: dict[str, object]) -> None:
        if self._paper_restore_error is not None:
            return
        async with self._paper_checkpoint_lock:
            now = datetime.now(UTC)
            try:
                await self._paper_checkpoint.save({**payload, "checkpointed_at": now.isoformat()})
            except OSError as exc:
                self._paper_checkpoint_error = type(exc).__name__
                self._paper_local_checkpoint_retry_at = now + timedelta(seconds=5)
                logger.exception("Local paper checkpoint write failed")
            else:
                if self._paper_checkpoint_error is not None:
                    self._paper_force_full_entry_sweep = True
                self._paper_last_local_checkpoint_at = datetime.now(UTC)
                self._paper_checkpoint_error = None
                self._paper_local_checkpoint_retry_at = None

    async def _enqueue_persistence(self, batch: _PaperPersistenceBatch) -> None:
        # The portfolio aggregate is tiny and is the only state needed for a
        # safe restart. Persist it locally before treating PostgreSQL as a
        # best-effort audit destination.
        if batch.state is not None:
            await self._save_local_paper_checkpoint(batch.state)
        while self._paper_persistence_queue.full():
            try:
                self._paper_persistence_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._paper_persistence_queue.task_done()
            self._paper_persistence_dropped_batches += 1
        self._paper_persistence_queue.put_nowait(batch)

    async def _run_paper_persistence(self) -> None:
        while True:
            batches = [await self._paper_persistence_queue.get()]
            if self._settings.paper_persistence_coalesce_ms > 0:
                await asyncio.sleep(self._settings.paper_persistence_coalesce_ms / 1000)
            # Drain everything waiting, not an arbitrary slice of it. The merge
            # below keys records by id, so a longer drain collapses repeated
            # updates of the same signal or position into one row instead of
            # writing them across several round trips -- and a round trip to
            # the hosted audit database costs ~1.5s, long enough that a 32-batch
            # cap left the rest of a burst queued until the queue overflowed
            # and _enqueue_persistence dropped the oldest batches outright.
            # The queue is bounded, so this drain is bounded with it.
            while len(batches) < self._settings.paper_persistence_queue_max_batches:
                try:
                    batches.append(self._paper_persistence_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            batch = self._merge_persistence_batches(batches)
            if getattr(self, "_paper_journal", None) is not None:
                try:
                    await self._paper_journal.append(
                        batch.signals, batch.fills,
                        f"{self._code_revision}/{self._paper_profile_revision}",
                    )
                except (OSError, sqlite3.Error) as exc:
                    self._paper_journal_error = type(exc).__name__
                    logger.warning("Paper decision journal unavailable: %s", self._paper_journal_error)
                else:
                    self._paper_journal_error = None
            retry_delay = 0.25
            consecutive_failures = 0
            while True:
                started = perf_counter()
                try:
                    await self._paper_repository.save(
                        # Local checkpoint already took `state` unconditionally
                        # in _enqueue_persistence; only the database mirror is
                        # throttled.
                        state=batch.state if batch.mirror_state_to_db else None,
                        signals=list(batch.signals),
                        orders=list(batch.orders),
                        positions=list(batch.positions),
                        fills=list(batch.fills),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._paper_persistence_error = type(exc).__name__
                    consecutive_failures += 1
                    logger.warning(
                        "Paper persistence unavailable; retrying in %.2fs: %s: %s",
                        retry_delay,
                        type(exc).__name__,
                        str(exc)[:400],
                    )
                    # pool_pre_ping only discards a connection whose disconnect
                    # exception its dialect recognizes as one; a Render-side
                    # reset that surfaces as InvalidAuthorizationSpecification
                    # Error is not on that list, so a poisoned pool keeps
                    # handing back the same broken connections forever
                    # otherwise -- this is what a manual service restart was
                    # fixing every time, done automatically instead.
                    if consecutive_failures % 3 == 0:
                        try:
                            await self._database.reset_pool()
                        except Exception:
                            logger.warning(
                                "Connection pool reset failed; will keep retrying"
                            )
                    await asyncio.sleep(retry_delay)
                    # 2026-09-06: measured directly against the live DB (a
                    # fresh, unpooled asyncpg.connect(), no app code involved)
                    # -- Render's InvalidAuthorizationSpecificationError is a
                    # RANDOM per-attempt rejection, not a sustained outage or a
                    # poisoned pool: 3 of 4 back-to-back fresh connections
                    # failed this way and the 4th succeeded immediately. A 60s
                    # backoff cap was built for a real outage that needs
                    # waiting out; it only makes a problem that resolves
                    # within a handful of quick retries take far longer than
                    # it has to. Capped low instead so a bad streak keeps
                    # retrying every few seconds rather than settling into a
                    # 60s wait for what usually clears on the next attempt.
                    retry_delay = min(retry_delay * 2, 3.0)
                    continue
                self._paper_persistence_error = None
                self._remember_persisted_audit_records(batch)
                persisted_at = datetime.now(UTC)
                self._paper_last_persisted_at = persisted_at
                self._paper_last_persistence_ms = (perf_counter() - started) * 1000
                self._paper_last_persisted_signals = len(batch.signals)
                last_pruned_at = getattr(self, "_paper_signal_events_pruned_at", None)
                prune_due = last_pruned_at is None or persisted_at - last_pruned_at >= timedelta(
                    hours=1
                )
                prune = getattr(self._paper_repository, "prune_paper_history", None)
                if prune_due and prune is not None:
                    try:
                        await prune(
                            before=persisted_at
                            - timedelta(hours=self._settings.paper_audit_retention_hours),
                            keep_order_ids={
                                item.order_id
                                for item in self._paper.orders.values()
                                if item.status in {"OPEN", "PARTIAL"}
                            },
                            keep_position_ids={
                                item.position_id for item in self._paper.positions.values()
                            },
                            keep_fill_ids={
                                item.trade_id for item in self._paper.closed_trades[-1000:]
                            },
                        )
                    except Exception as exc:
                        logger.warning(
                            "Paper signal event pruning unavailable: %s",
                            type(exc).__name__,
                        )
                    else:
                        self._paper_signal_events_pruned_at = persisted_at
                elif prune_due:
                    # Compatibility with lightweight repository doubles and old
                    # deployments during a rolling upgrade.
                    prune_events = getattr(self._paper_repository, "prune_signal_events", None)
                    if prune_events is not None:
                        try:
                            await prune_events(
                                before=persisted_at
                                - timedelta(hours=self._settings.paper_audit_retention_hours)
                            )
                        except Exception as exc:
                            logger.warning(
                                "Paper signal event pruning unavailable: %s",
                                type(exc).__name__,
                            )
                        else:
                            self._paper_signal_events_pruned_at = persisted_at
                for _ in batches:
                    self._paper_persistence_queue.task_done()
                break

    @staticmethod
    def _merge_persistence_batches(
        batches: Sequence[_PaperPersistenceBatch],
    ) -> _PaperPersistenceBatch:
        state = next(
            (batch.state for batch in reversed(batches) if batch.state is not None),
            None,
        )

        def merged_records(attribute: str) -> tuple[dict[str, object], ...]:
            records: dict[str, dict[str, object]] = {}
            for batch in batches:
                values = getattr(batch, attribute)
                if not isinstance(values, tuple):
                    raise TypeError("Paper persistence batch records must be tuples")
                for value in values:
                    records[str(value["id"])] = value
            return tuple(records.values())

        return _PaperPersistenceBatch(
            state=state,
            signals=merged_records("signals"),
            orders=merged_records("orders"),
            positions=merged_records("positions"),
            fills=merged_records("fills"),
            # If any batch in the drain was due for the database mirror, the
            # merged one is too -- the merge keeps only the newest state, so
            # dropping the flag here would skip that mirror entirely.
            mirror_state_to_db=any(batch.mirror_state_to_db for batch in batches),
        )

    # The read model only feeds the HTTP/dashboard view. Rebuilding it costs
    # several full passes over every order ever created plus three sorts, and
    # the market reactor was doing that on every coalesced book event -- the
    # other half of the 96%-of-a-core saturation the profiler found on
    # 2026-09-06. A second of staleness is invisible on a dashboard; a
    # saturated event loop is not, because every book update then queues
    # behind this work.
    _READ_MODEL_MIN_INTERVAL_SECONDS = 1.0

    def _sync_paper_read_model(self, *, throttled: bool = False) -> None:
        if throttled:
            now = perf_counter()
            last = self._read_model_synced_at
            if last is not None and now - last < self._READ_MODEL_MIN_INTERVAL_SECONDS:
                return
            self._read_model_synced_at = now
        else:
            self._read_model_synced_at = perf_counter()
        self._read_model.paper_account = self._paper.account()
        self._read_model.paper_orders = sorted(
            self._paper.orders.values(),
            key=lambda item: item.submitted_at,
            reverse=True,
        )
        self._read_model.paper_positions = sorted(
            self._paper.positions.values(),
            key=lambda item: item.opened_at,
            reverse=True,
        )
        self._read_model.paper_trades = sorted(
            self._paper.closed_trades, key=lambda item: item.closed_at, reverse=True
        )
        latest_signals: dict[str, PaperSignal] = {}
        for signal in self._paper.signals:
            latest_signals[signal.token_id] = signal
        self._read_model.paper_signals = sorted(
            latest_signals.values(),
            key=lambda item: item.generated_at,
            reverse=True,
        )

    def _notify_paper_events(self) -> None:
        """Queue newly observed paper fills and exits without delaying trading."""

        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        for order in self._paper.orders.values():
            filled_shares = order.original_shares - order.remaining_shares
            event_id = f"entry-{order.order_id}"
            if (
                order.purpose == "ENTRY"
                and filled_shares > 0
                and event_id not in self._dry_run_mirrored_entry_ids
            ):
                self._dry_run_mirrored_entry_ids.add(event_id)
                self._mirror_dry_run_entry(order, filled_shares, event_id)
            if (
                order.purpose == "ENTRY"
                and filled_shares > 0
                and event_id not in self._telegram_notified_entry_ids
            ):
                self._telegram_notified_entry_ids.add(event_id)
                cost = filled_shares * order.limit_price
                local_time = order.submitted_at.astimezone(timezone)
                position = self._paper.positions.get(order.market_id)
                exit_price = position.exit_order_price if position is not None else Decimal("0.99")
                queue_ahead = (
                    position.exit_queue_ahead_shares if position is not None else Decimal(0)
                )
                self._telegram.notify(
                    "\n".join(
                        (
                            "<b>🟢💸 ENTRADA EJECUTADA · PAPER</b>",
                            "<code>🧪 SHADOW MODE</code>",
                            "────────────────────",
                            f"🌎 <b>{_telegram_text(order.city)}</b>  ·  🎲 {order.outcome}",
                            f"📜 <i>{_telegram_text(order.title)}</i>",
                            "",
                            f"📦 <b>Acciones</b>  <code>{filled_shares:.2f}</code>",
                            f"🏷️ <b>Precio</b>  <code>{order.limit_price:.2f}</code>",
                            f"💳 <b>Notional</b>  <code>${cost:.2f}</code>",
                            _bot_win_probability_line(
                                order.model_probability,
                                sealed=order.monotonic_at_submit
                                or order.first_mover_tier != "none",
                            ),
                            *(
                                (
                                    f"⚡ <b>First mover</b>  <code>{_telegram_text(order.first_mover_tier)}</code>",
                                    "📡 <b>Fuentes</b>  "
                                    + _telegram_text(", ".join(order.confirming_sources)),
                                )
                                if order.first_mover_tier != "none"
                                else ()
                            ),
                            f"📤 <b>Salida publicada</b>  <code>{exit_price:.2f}</code>",
                            f"🚦 <b>Cola inicial</b>  <code>{queue_ahead:.2f}</code> acciones",
                            f"🕒 <b>Hora</b>  {local_time:%d/%m/%Y %H:%M} CDMX",
                            "",
                            "🔔 <i>Entrada registrada correctamente</i>",
                            "⚠️ <i>Simulación: no se mueve dinero real.</i>",
                        )
                    )
                )
        for trade in self._paper.closed_trades:
            is_resolution = trade.reason in {
                "market_resolution_win",
                "market_resolution_loss",
            }
            if not is_resolution and trade.trade_id not in self._dry_run_mirrored_trade_ids:
                self._dry_run_mirrored_trade_ids.add(trade.trade_id)
                self._mirror_dry_run_exit(trade)
            if trade.trade_id in self._telegram_notified_trade_ids:
                continue
            self._telegram_notified_trade_ids.add(trade.trade_id)
            pnl_sign = "+" if trade.pnl >= 0 else ""
            header = "🔴 PÉRDIDA · PAPER" if trade.pnl < 0 else "🔵 VENTA · PAPER"
            local_time = trade.closed_at.astimezone(timezone)
            invested = trade.entry_average * trade.shares
            return_pct = (trade.pnl / invested * 100) if invested > 0 else Decimal(0)
            return_sign = "+" if return_pct >= 0 else ""
            reason_text = _paper_trade_reason(trade.reason)
            self._telegram.notify(
                "\n".join(
                    (
                        f"<b>{header}</b>",
                        "<code>📤 CIERRE COMPLETO · SHADOW MODE</code>",
                        "━━━━━━━━━━━━━━━━━━",
                        f"🌎 <b>{_telegram_text(trade.city)}</b>  ·  🎲 <b>{trade.outcome}</b>",
                        f"📜 <i>{_telegram_text(trade.title)}</i>",
                        f"📅 <b>Fecha del mercado</b>  <code>{trade.target_date:%d/%m/%Y}</code>",
                        "",
                        "💼 <b>Resultado de la operación</b>",
                        f"📦 Acciones  <code>{trade.shares:.2f}</code>",
                        f"📥 Entrada  <code>{trade.entry_average:.3f}</code>   ·   📤 Salida  <code>{trade.exit_price:.2f}</code>",
                        f"💰 <b>P&amp;L</b>  <code>{pnl_sign}${trade.pnl:.2f}</code>  <i>({return_sign}{return_pct:.2f}%)</i>",
                        f"💸 Comisiones  <code>${trade.entry_fee + trade.exit_fee:.2f}</code>",
                        f"⏱️ Duración  <code>{_short_duration(float(trade.hold_seconds))}</code>",
                        f"🕒 Cerrada  <code>{local_time:%d/%m/%Y %H:%M:%S}</code> CDMX",
                        "",
                        "🔎 <b>Cómo se cerró</b>",
                        f"<i>{_telegram_text(reason_text)}</i>",
                        "",
                        (
                            "✅ <i>Posición cerrada y saldo actualizado.</i>"
                            if trade.pnl >= 0
                            else "🛑 <i>Se registró una pérdida; saldo actualizado.</i>"
                        ),
                        "⚠️ <i>Paper/shadow: no se mueve dinero real.</i>",
                    )
                )
            )

    @staticmethod
    def _book_received_at(book: LocalOrderBook | None) -> datetime | None:
        if book is None:
            return None
        timestamp_ms = book.validated_at_ms or book.received_at_ms or book.timestamp_ms
        if timestamp_ms is None:
            return None
        return datetime.fromtimestamp(timestamp_ms / 1000, UTC)

    def _market_stream_connected(self) -> bool:
        return bool(self._market_streams) and all(
            stream.connected for stream in self._market_streams
        )

    def _mirror_dry_run_entry(
        self, order: PaperOrder, filled_shares: Decimal, event_id: str
    ) -> None:
        book = self._book_cache.get(order.token_id)
        immediate = bool(
            order.aggressive_after is not None and order.aggressive_after <= order.submitted_at
        )
        time_in_force = TimeInForce.FOK if immediate else TimeInForce.GTC
        available_depth = (
            book.ask_depth_between(order.minimum_entry_price, order.max_entry_price)
            if book is not None
            else Decimal(0)
        )
        result = self._dry_run_execution.submit(
            DryRunOrderIntent(
                client_order_id=event_id,
                market_id=order.market_id,
                token_id=order.token_id,
                side=OrderSide.BUY,
                time_in_force=time_in_force,
                price=order.limit_price,
                shares=filled_shares,
                created_at=order.submitted_at,
                book_received_at=self._book_received_at(book),
                available_depth=available_depth,
                expires_at=None,
            ),
            market_stream_connected=self._market_stream_connected(),
        )
        if not result.accepted:
            logger.info(
                "Dry-run live entry rejected client_order_id=%s reasons=%s",
                event_id,
                ",".join(result.reasons),
            )

    def _mirror_dry_run_exit(self, trade: PaperClosedTrade) -> None:
        token_id = trade.token_id or next(
            (
                order.token_id
                for order in self._paper.orders.values()
                if order.market_id == trade.market_id
            ),
            "",
        )
        book = self._book_cache.get(token_id)
        if book is None:
            entry_order = next(
                (
                    order
                    for order in self._paper.orders.values()
                    if order.market_id == trade.market_id and order.purpose == "ENTRY"
                ),
                None,
            )
            book = self._book_cache.get(entry_order.token_id) if entry_order is not None else None
        available_depth = (
            book.bid_depth_at_or_above(trade.exit_price) if book is not None else Decimal(0)
        )
        result = self._dry_run_execution.submit(
            DryRunOrderIntent(
                client_order_id=f"exit-{trade.trade_id}",
                market_id=trade.market_id,
                token_id=token_id,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.FOK,
                price=trade.exit_price,
                shares=trade.shares,
                created_at=trade.closed_at,
                book_received_at=self._book_received_at(book),
                available_depth=available_depth,
                full_exit=True,
            ),
            market_stream_connected=self._market_stream_connected(),
        )
        if not result.accepted:
            logger.info(
                "Dry-run live exit rejected trade_id=%s reasons=%s",
                trade.trade_id,
                ",".join(result.reasons),
            )

    def execution_readiness(self) -> dict[str, object]:
        """Expose live-shaped dry-run evidence while real submission stays absent."""

        shadow_live_blockers: list[str] = []
        if not self._settings.paper_shadow_live_enabled:
            shadow_live_blockers.append("shadow_live_disabled")
        if not self._market_stream_connected():
            shadow_live_blockers.append("market_stream_disconnected")
        if self._paper_cycle_is_stale():
            shadow_live_blockers.append("paper_cycle_stale")
        if self._paper_weather_refresh_error:
            shadow_live_blockers.append("weather_provider_unhealthy")
        if (
            self._settings.paper_forecast_ensemble_enabled
            and self._paper_forecast_refresh_error
        ):
            shadow_live_blockers.append("forecast_provider_unhealthy")
        if self._paper_restore_error is not None or self._paper_checkpoint_error is not None:
            shadow_live_blockers.append("paper_local_checkpoint_unhealthy")
        if self._paper_resolution_error:
            shadow_live_blockers.append("resolution_provider_unhealthy")
        # The adapter is implemented and can be tested independently, but the
        # paper engine remains the selected execution loop until an explicit
        # live canary integration/review is completed.
        real_blockers = ["live_router_not_wired_to_trading_loop"]
        real_blockers.extend(self._live_execution.blockers())
        real_blockers.extend(["authenticated_user_stream_not_configured", "geoblock_not_verified"])
        real_blockers.extend(shadow_live_blockers)
        snapshot = asdict(self._dry_run_execution.snapshot())
        return {
            "mode": ("shadow_live" if self._settings.paper_shadow_live_enabled else "paper"),
            "code_revision": self._code_revision,
            "paper_profile_revision": self._paper_profile_revision,
            "paper_profile": self._paper_profile,
            "ready_for_shadow_live": not shadow_live_blockers,
            "ready_for_live": False,
            "execution_remains_disabled": True,
            "shadow_live_blockers": sorted(set(shadow_live_blockers)),
            "live_blockers": sorted(set(real_blockers)),
            "warnings": (["paper_persistence_unhealthy"] if self._paper_persistence_error else []),
            "order_policy": {
                "entry_time_in_force": ["GTC", "FOK"],
                "exit_time_in_force": "FOK",
                "full_exit_required": True,
                "final_exit_price": str(self._settings.paper_exit_final),
                "max_book_age_seconds": min(
                    self._settings.paper_entry_book_max_age_seconds,
                    self._settings.paper_exit_book_max_age_seconds,
                ),
                "max_order_notional": str(self._settings.paper_max_order_notional),
                "cancel_on_disconnect": True,
            },
            "performance": {
                "decision_cycle_ms": self._paper_last_cycle_ms,
                "market_reaction_latency_ms": self._paper_last_reaction_latency_ms,
                "market_stream_connected": self._market_stream_connected(),
                "market_stream_connections": len(self._market_streams),
                "market_stream_tokens": len(self._market_stream_tokens),
                "persistence_queue_depth": self._paper_persistence_queue.qsize(),
                "persistence_queue_capacity": (self._settings.paper_persistence_queue_max_batches),
                "persistence_dropped_batches": (self._paper_persistence_dropped_batches),
            },
            "dry_run_router": snapshot,
            "live_router": self._live_execution.snapshot(),
        }

    def _paper_cycle_is_stale(self, now: datetime | None = None) -> bool:
        if self._settings.execution_mode is not ExecutionMode.PAPER:
            return False
        if self._paper.last_cycle_at is None:
            return True
        checked_at = now or datetime.now(UTC)
        maximum_age = max(10.0, self._settings.paper_cycle_seconds * 5)
        return (checked_at - self._paper.last_cycle_at).total_seconds() > maximum_age

    def _maybe_send_daily_summary(self, now: datetime) -> None:
        if not (self._settings.telegram_daily_summary_enabled and self._settings.telegram_enabled):
            return
        timezone = ZoneInfo(self._settings.paper_trading_timezone)
        local_now = now.astimezone(timezone)
        summary_date = local_now.date()
        if summary_date in self._telegram_summary_dates:
            return
        summary_time = (
            self._settings.telegram_daily_summary_hour,
            self._settings.telegram_daily_summary_minute,
        )
        if (local_now.hour, local_now.minute) < summary_time:
            return
        trades = [
            trade
            for trade in self._paper.closed_trades
            if trade.closed_at.astimezone(timezone).date() == summary_date
        ]
        total = sum((trade.pnl for trade in trades), Decimal(0))
        wins = sum(1 for trade in trades if trade.pnl > 0)
        losses = sum(1 for trade in trades if trade.pnl < 0)
        sign = "+" if total >= 0 else ""
        result = "✅ GANANCIA" if total >= 0 else "🔴 PÉRDIDA"
        account = self._paper.account()
        self._telegram.notify(
            "\n".join(
                (
                    f"<b>📊📅 RESUMEN DIARIO · {result}</b>",
                    "<code>🧪 PAPER · SHADOW</code>",
                    "────────────────────",
                    f"🗓 <b>Fecha</b>  {_telegram_text(summary_date)}",
                    f"💰 <b>P&amp;L</b>  <code>{sign}${total:.2f}</code>",
                    f"🔁 <b>Operaciones cerradas</b>  {len(trades)}",
                    f"✅ <b>Ganadas</b>  {wins}   ·   🔴 <b>Pérdidas</b>  {losses}",
                    f"🏦 <b>Equity</b>  <code>${account.equity:.2f}</code>",
                    f"📦 <b>Posiciones abiertas</b>  {account.open_positions}",
                )
            )
        )
        self._telegram_summary_dates.add(summary_date)

    def _telegram_diagnostics(self) -> str:
        """Operator-facing health report: is the bot well, and if not, where.

        Built from the same `health()` payload that `/healthz` serves, so the
        chat view and the HTTP view can never disagree. The verdict at the top
        is derived from concrete checks rather than restating `status`, and the
        rejection breakdown is included because "why is it not trading" is the
        question this command actually gets asked.
        """

        report = self.health()

        def number(key: str) -> float | None:
            value = report.get(key)
            return float(value) if isinstance(value, int | float) else None

        def milliseconds(key: str) -> str:
            value = number(key)
            return f"{value:.0f} ms" if value is not None else "—"

        def integer(key: str) -> int:
            value = number(key)
            return int(value) if value is not None else 0

        problems: list[str] = []
        warnings: list[str] = []

        error_keys = {
            "paper_last_error": "ciclo",
            "paper_weather_refresh_error": "clima",
            "paper_hot_weather_refresh_error": "clima rápido",
            "paper_fast_weather_refresh_error": "clima 3s",
            "paper_primary_source_refresh_error": "fuente contractual",
            "paper_forecast_refresh_error": "pronóstico",
            "paper_market_stream_error": "WebSocket",
            "paper_persistence_error": "persistencia",
            "paper_resolution_error": "resolución",
        }
        for key, label in error_keys.items():
            value = report.get(key)
            if value:
                problems.append(f"{label}: {_telegram_text(value)}")

        connected = integer("paper_market_stream_connected_connections")
        expected = integer("paper_market_stream_connections")
        if expected and connected < expected:
            problems.append(f"WebSocket {connected}/{expected}")
        if integer("paper_cycle_stale"):
            problems.append("ciclo estancado")

        throttled = integer("paper_clob_throttled_responses")
        if throttled:
            problems.append(f"CLOB throttled ×{throttled}")
        # Polymarket queues rather than rejecting, so throttling shows up as
        # latency with the error counter still at zero.
        p95 = number("paper_clob_latency_p95_ms")
        if throttled == 0 and p95 is not None and p95 > 1000:
            warnings.append(f"CLOB p95 alto ({p95:.0f} ms) sin 429 — posible encolado")
        queue_depth = integer("paper_persistence_queue_depth")
        queue_capacity = integer("paper_persistence_queue_capacity")
        if queue_capacity and queue_depth > queue_capacity // 2:
            warnings.append(f"cola de persistencia {queue_depth}/{queue_capacity}")
        if integer("paper_persistence_dropped_batches"):
            problems.append(
                f"lotes de persistencia descartados ×{integer('paper_persistence_dropped_batches')}"
            )
        if integer("paper_orphan_position_count"):
            problems.append(f"posiciones huérfanas ×{integer('paper_orphan_position_count')}")

        if problems:
            verdict = f"🔴 <b>Con problemas</b> · {len(problems)}"
        elif warnings:
            verdict = f"🟠 <b>Atención</b> · {len(warnings)}"
        else:
            verdict = "🟢 <b>Todo en orden</b>"

        lines = [
            "<b>🩺 DIAGNÓSTICO DEL BOT · PAPER</b>",
            "<code>🧪 SHADOW MODE</code>",
            "━━━━━━━━━━━━━━━━━━",
            f"{verdict}  ·  estado <code>{_telegram_text(report.get('status'))}</code>",
        ]
        # A pause is the most likely explanation for "it stopped trading", so
        # it belongs above everything else rather than buried in a section.
        if integer("paper_entries_paused"):
            lines.append("⏸️ <b>PAUSADO por el operador</b> — no abre entradas")
        for problem in problems:
            lines.append(f"  🔴 {problem}")
        for warning in warnings:
            lines.append(f"  🟠 {warning}")

        lines.extend(
            (
                "",
                "<b>⚙️ MOTOR</b>",
                f"⏱ Ciclo <code>{milliseconds('paper_cycle_ms')}</code>"
                f"  ·  reacción <code>{milliseconds('paper_reaction_latency_ms')}</code>",
                f"🎛 Mercados <code>{integer('paper_discovered_market_count')}</code>"
                f"  ·  candidatos <code>{integer('paper_candidate_count')}</code>",
                "",
                "<b>📡 MERCADO</b>",
                f"🔌 WebSocket <code>{connected}/{expected}</code>"
                f"  ·  reconexiones <code>{integer('paper_market_stream_reconnects')}</code>",
                f"📚 Libros <code>{integer('paper_fresh_book_count')}</code> frescos"
                f"  ·  <code>{integer('paper_stale_or_desynchronized_book_count')}</code> rancios",
                f"🔧 Reparaciones desync <code>{integer('paper_market_stream_desync_repairs')}</code>",
                f"🌐 CLOB p50 <code>{milliseconds('paper_clob_latency_p50_ms')}</code>"
                f"  ·  p95 <code>{milliseconds('paper_clob_latency_p95_ms')}</code>",
                (
                    f"✅ Sin throttling ({integer('paper_clob_request_count')} peticiones)"
                    if throttled == 0
                    else f"🔴 Throttled ×{throttled}"
                ),
                "",
                "<b>🌡 CLIMA</b>",
                f"🔥 Carril caliente <code>{integer('paper_hot_weather_station_count')}</code>"
                f"  ·  estaciones <code>{integer('paper_weather_station_count')}</code>",
                f"⚡ Disparo contractual "
                f"<code>{_diag_seconds(number('paper_primary_source_trigger_delay_seconds'))}</code>",
                f"📄 Retraso mínimo de página "
                f"<code>{_diag_seconds(number('paper_primary_source_page_lag_min_seconds'))}</code>",
            )
        )
        blind = report.get("paper_blind_station_ids")
        quarantined = report.get("paper_quarantined_station_ids")
        if quarantined:
            lines.append(f"🚫 En cuarentena  <code>{_telegram_text(quarantined)}</code>")
        if blind:
            lines.append(f"🙈 Sin dato contractual  <code>{_telegram_text(blind)}</code>")

        lines.extend(
            (
                "",
                "<b>🎯 POR QUÉ NO OPERA</b>",
                f"🔔 Señales <code>{integer('paper_recent_signal_count')}</code>"
                f"  ·  autorizadas <code>{integer('paper_recent_authorized_signal_count')}</code>",
            )
        )
        raw_reasons = report.get("paper_recent_top_rejection_reasons")
        if isinstance(raw_reasons, str) and raw_reasons:
            for entry in raw_reasons.split(",")[:5]:
                reason, _, count = entry.partition(":")
                lines.append(
                    f"  · {_telegram_text(_rejection_reason_text(reason))}"
                    f"  <code>×{_telegram_text(count or '?')}</code>"
                )
        else:
            lines.append("  · sin rechazos registrados")

        lines.extend(
            (
                "",
                "<b>💾 PERSISTENCIA</b>",
                f"📥 Cola <code>{queue_depth}/{queue_capacity}</code>"
                f"  ·  descartados <code>{integer('paper_persistence_dropped_batches')}</code>",
                "",
                f"🧾 <b>Historial</b>  {integer('paper_closed_trade_count')} cerradas"
                f"  ·  ✅ {integer('paper_closed_trade_win_count')} ganadas",
                "🔒 <i>El envío de órdenes reales continúa deshabilitado.</i>",
            )
        )
        return "\n".join(lines)

    async def _handle_telegram_command(self, raw_command: str) -> str | list[str]:
        command = raw_command.strip().split(maxsplit=1)[0].casefold().split("@", 1)[0]
        if command in {"/ayuda", "/help", "/start"}:
            return (
                "<b>🤖 WEATHER TRADER · PAPER</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "<b>Comandos disponibles</b>\n"
                "<code>/estado</code> · banca y P&amp;L\n"
                "<code>/diagnostico</code> · salud del bot y por qué no opera\n"
                "<code>/hoy</code> · operaciones cerradas\n"
                "<code>/posiciones</code> · posiciones abiertas\n"
                "<code>/ordenes</code> · órdenes abiertas\n"
                "<code>/ayuda</code> · esta ayuda"
            )
        if command in {"/diagnostico", "/diagnóstico", "/salud"}:
            return self._telegram_diagnostics()
        if command == "/estado":
            account = self._paper.account()
            readiness = self.execution_readiness()
            pnl_sign = "+" if account.realized_pnl >= 0 else ""
            unrealized_sign = "+" if account.unrealized_pnl >= 0 else ""
            available_sign = "✅" if account.available_to_deploy > 0 else "⏸️"
            return "\n".join(
                (
                    "<b>📊💼 ESTADO DEL BOT · PAPER</b>",
                    "<code>🧪 SHADOW MODE</code>",
                    "────────────────────",
                    "",
                    f"🏦 <b>Equity</b>  <code>${account.equity:.2f}</code>",
                    f"💵 <b>Efectivo</b>  <code>${account.cash:.2f}</code>",
                    f"📈 <b>P&amp;L realizado</b>  <code>{pnl_sign}${account.realized_pnl:.2f}</code>",
                    f"📉 <b>P&amp;L abierto</b>  <code>{unrealized_sign}${account.unrealized_pnl:.2f}</code>",
                    "",
                    f"{available_sign} <b>Disponible para operar</b>  <code>${account.available_to_deploy:.2f}</code>",
                    f"📊 <b>Límite operativo dinámico</b>  <code>${account.deploy_limit:.2f}</code>",
                    "🛡️ <b>Reserva</b>  <code>desactivada</code>",
                    f"🔥 <b>Capital desplegado</b>  <code>${account.deployed:.2f}</code>",
                    "",
                    f"📦 <b>Posiciones</b>  {account.open_positions}   ·   🧾 <b>Órdenes</b>  {account.open_orders}",
                    f"✅ <b>Ganadas</b>  {account.wins}   ·   🔴 <b>Pérdidas</b>  {account.losses}",
                    f"🔔 <b>Señales hoy</b>  {account.signals_today}   ·   🎯 <b>Llenados</b>  {account.fills_today}",
                    "",
                    (
                        "🟢 <b>Shadow-live</b>  <code>listo</code>"
                        if readiness["ready_for_shadow_live"]
                        else "🟠 <b>Shadow-live</b>  <code>esperando datos sanos</code>"
                    ),
                    "🔒 <i>El envío de órdenes reales continúa deshabilitado.</i>",
                )
            )
        if command == "/hoy":
            timezone = ZoneInfo(self._settings.paper_trading_timezone)
            today = datetime.now(UTC).astimezone(timezone).date()
            trades = [
                trade
                for trade in self._paper.closed_trades
                if trade.closed_at.astimezone(timezone).date() == today
            ]
            total = sum((trade.pnl for trade in trades), Decimal(0))
            sign = "+" if total >= 0 else ""
            wins = sum(1 for trade in trades if trade.pnl > 0)
            losses = sum(1 for trade in trades if trade.pnl < 0)
            best = max((trade.pnl for trade in trades), default=Decimal(0))
            worst = min((trade.pnl for trade in trades), default=Decimal(0))
            avg_hold = (
                sum((trade.hold_seconds for trade in trades), Decimal(0)) / Decimal(len(trades))
                if trades
                else Decimal(0)
            )
            lines = [
                "<b>📅📈 RESULTADOS DE HOY · PAPER</b>",
                "<code>🧪 SHADOW MODE</code>",
                "────────────────────",
                f"🗓 <b>Fecha</b>  {_telegram_text(today)}",
                f"💰 <b>P&amp;L total</b>  <code>{sign}${total:.2f}</code>",
                f"🔁 <b>Operaciones cerradas</b>  {len(trades)}",
                f"✅ <b>Ganadas</b>  {wins}   ·   🔴 <b>Pérdidas</b>  {losses}",
                f"🏆 <b>Mejor</b>  <code>+${best:.2f}</code>   ·   🧊 <b>Peor</b>  <code>${worst:.2f}</code>",
                f"⏱️ <b>Duración media</b>  <code>{_short_duration(float(avg_hold))}</code>",
                "",
                "<b>🧾 Últimos cierres</b>",
            ]
            if not trades:
                lines.append("🌙 Sin operaciones cerradas todavía hoy.")
            for trade in trades[-8:][::-1]:
                trade_sign = "+" if trade.pnl >= 0 else ""
                icon = "✅" if trade.pnl >= 0 else "🔴"
                lines.append(
                    f"{icon} <b>{_telegram_text(trade.city)}</b> · {trade.outcome}  "
                    f"<code>{trade_sign}${trade.pnl:.2f}</code>  ·  {trade.exit_price:.2f}"
                )
            return "\n".join(lines)
        if command == "/posiciones":
            if not self._paper.positions:
                recent_trades = sorted(
                    self._paper.closed_trades,
                    key=lambda item: item.closed_at,
                    reverse=True,
                )[:8]
                lines = [
                    "<b>📦 POSICIONES · PAPER</b>",
                    "<code>🧪 SHADOW MODE</code>",
                    "────────────────────",
                    "🟢 <b>No hay posiciones abiertas</b>",
                    "⚡ El bot las cierra rápidamente cuando llegan al objetivo.",
                ]
                if recent_trades:
                    lines.extend(("", "<b>🕘 Últimas posiciones cerradas</b>"))
                    for trade in recent_trades:
                        icon = "✅" if trade.pnl >= 0 else "🔴"
                        pnl_sign = "+" if trade.pnl >= 0 else ""
                        lines.append(
                            f"{icon} {_telegram_text(trade.city)} · {trade.outcome}  "
                            f"<code>{pnl_sign}${trade.pnl:.2f}</code>  · {trade.exit_price:.2f}"
                        )
                return "\n".join(lines)
            now = datetime.now(UTC)
            positions = list(self._paper.positions.values())
            # A portfolio total answers "how exposed am I right now" without
            # making the reader add up the blocks below by hand.
            deployed = sum((item.cost_basis for item in positions), Decimal(0))
            open_pnl = sum((_position_fair_pnl(item)[0] for item in positions), Decimal(0))
            open_pct = (open_pnl / deployed * 100) if deployed > 0 else Decimal(0)
            sealed_count = sum(1 for item in positions if _position_is_sealed(item))
            stopping = sum(1 for item in positions if item.stop_loss_since is not None)
            header = [
                "<b>📦 POSICIONES ABIERTAS · PAPER</b>",
                "<code>🧪 SHADOW MODE · seguimiento en tiempo real</code>",
                "━━━━━━━━━━━━━━━━━━",
                f"📦 <b>{len(positions)}</b> abiertas"
                f"  ·  🔥 <code>${deployed:.2f}</code> desplegado",
                f"{'🟢' if open_pnl >= 0 else '🔴'} <b>P&amp;L abierto</b>"
                f"  <code>{open_pnl:+.2f}</code>  (<code>{open_pct:+.1f}%</code>)",
                f"🔒 <b>Selladas</b>  {sealed_count}/{len(positions)}"
                + (f"  ·  ⚠️ <b>stop activo</b>  {stopping}" if stopping else ""),
                *(
                    (
                        f"🪜 <b>Escalera</b> nivel {self._paper.sizing_level}"
                        f" (×{self._paper.sizing_ladder_multiplier():.2f})"
                        f"  ·  racha {self._paper.sizing_consecutive_wins}/{self._settings.paper_sizing_ladder_step_wins}",
                    )
                    if hasattr(self._paper, "sizing_ladder_multiplier")
                    else ()
                ),
                "━━━━━━━━━━━━━━━━━━",
            ]
            blocks: list[list[str]] = []
            for index, position in enumerate(positions, start=1):
                best_bid = f"{position.best_bid:.2f}" if position.best_bid is not None else "—"
                fair_pnl, air_pocket = _position_fair_pnl(position)
                pnl_icon = "🟢" if fair_pnl >= 0 else "🔴"
                # Dollars alone do not say whether a move is material: the same
                # -$2 is noise on a $60 position and a rout on a $5 one.
                pnl_pct = (
                    fair_pnl / position.cost_basis * 100
                    if position.cost_basis > 0
                    else Decimal(0)
                )
                air_pocket_line = (
                    (
                        f"🫧 <b>Hueco de liquidez</b>: comprador lejos ({position.best_bid:.2f}),"
                        f" vendedores firmes ({position.best_ask:.2f})"
                        f"  ·  si vendieras ahora <code>{position.unrealized_pnl:+.2f}</code>"
                        "  ·  el bot aguanta (el stop exige que también bajen los vendedores)"
                    )
                    if air_pocket and position.best_bid is not None and position.best_ask is not None
                    else None
                )
                # A real buyer has not necessarily shown up anywhere near the
                # 0.99 we are asking -- naming that plainly beats a bare
                # subtraction ("faltan 0.48"), which reads like a simple
                # countdown to a sale that is not actually progressing.
                buyer_status = (
                    "sin comprador real cerca todavía"
                    if position.best_bid is None
                    or position.exit_order_price - position.best_bid > Decimal("0.10")
                    else "comprador acercándose"
                )
                # Grouped as one line per topic (dinero, probabilidad, clima,
                # libro, estado) with a blank line to separate the question
                # from the facts, rather than one emoji-labeled line per
                # individual field -- the same numbers, but scannable instead
                # of a wall of icons.
                market_href = _polymarket_event_href(
                    self._read_model.markets.get(position.market_id)
                )
                title_text = f"<i>{_telegram_text(position.title)}</i>"
                title_line = (
                    f'<a href="{escape(market_href, quote=True)}">{title_text}</a>'
                    if market_href
                    else title_text
                )
                blocks.append(
                    [
                        f"<b>{index}. {_telegram_text(position.city)}</b> · {position.outcome}",
                        title_line,
                        "",
                        f"{pnl_icon} <b>{fair_pnl:+.2f}</b>"
                        f" (<code>{pnl_pct:+.1f}%</code>) a valor de mercado"
                        f"  ·  {position.shares:.2f} acciones @ {position.average_entry:.2f}",
                        *((air_pocket_line,) if air_pocket_line else ()),
                        _position_market_probability_line(position),
                        _bot_win_probability_line(
                            position.model_probability, sealed=_position_is_sealed(position)
                        ),
                        _position_risk_line(position, now),
                        *self._cached_position_observation_text(position, now),
                        f"📤 Vendiendo a {position.exit_order_price:.2f}"
                        f"  ·  comprador real ahora {best_bid} ({buyer_status})"
                        f"  ·  cola delante {position.exit_queue_ahead_shares:.2f}",
                        f"⏱ {_short_duration((now - position.opened_at).total_seconds())}"
                        f"  ·  {_telegram_text(_position_exit_status(position.exit_status))}",
                        "━━━━━━━━━━━━━━━━━━",
                    ]
                )
            return _paginate_telegram_blocks(header, blocks)
        if command == "/distribucion":
            if self._distribution is None:
                return "🎯 El carril de distribución está apagado."
            m = self._distribution.metrics()
            ledger = self._distribution.ledger
            lines = [
                "<b>🎯 DISTRIBUCIÓN · PAPER</b>",
                "<code>compra bins probables barato, vende cuando el mercado converge</code>",
                "━━━━━━━━━━━━━━━━━━",
                f"💵 Realizado <b>{ledger.realized_pnl:+.2f}</b>  ·  caja ${ledger.cash:.0f} de ${ledger.budget:.0f}",
                f"📊 Cerradas {m['dist_closed']} (✅ {m['dist_wins']} · 🔴 {m['dist_losses']})"
                + (f"  ·  gana {m['dist_avg_win']:+.2f} / pierde {m['dist_avg_loss']:+.2f} de media" if m['dist_avg_win'] is not None and m['dist_avg_loss'] is not None else ""),
                f"📦 Abiertas {m['dist_open_positions']} (${m['dist_open_cost']:.0f})  ·  eventos tomados {m['dist_events_entered']}",
                f"⏭ Saltadas: caro {m['dist_skipped_price']} · poco retorno {m['dist_skipped_return']}"
                f" · profundidad {m['dist_skipped_depth']} · presupuesto {m['dist_skipped_budget']}",
                "━━━━━━━━━━━━━━━━━━",
            ]
            for pos in sorted(ledger.positions.values(), key=lambda x: x.opened_at)[:20]:
                fair = pos.shares * pos.last_probability - pos.cost
                icon = (
                    "🟢" if fair >= 0
                    else ("🔴" if pos.last_probability <= self._settings.distribution_cut_probability else "🟡")
                )
                lines.append(
                    f"{icon} <b>{_telegram_text(pos.city)}</b> {pos.local_date:%d/%m} · "
                    f"{_telegram_text(pos.title[9:72])}" + "\n"
                    f"   pagó ${pos.cost:.2f} @ {pos.avg_price:.3f} · prob {pos.probability_at_entry:.0%} → <b>{pos.last_probability:.0%}</b>"
                    f" · valor esperado <code>{fair:+.2f}</code>"
                )
            return "\n".join(lines)
        if command == "/espejo":
            return "El carril espejo se retiró del motor paper."
        if command == "/ordenes":
            orders = [
                order
                for order in self._paper.orders.values()
                if order.status in {"OPEN", "PARTIAL"}
            ]
            if not orders:
                recent_orders = sorted(
                    self._paper.orders.values(),
                    key=lambda item: item.submitted_at,
                    reverse=True,
                )[:8]
                lines = [
                    "<b>🧾 ÓRDENES · PAPER</b>",
                    "<code>🧪 SHADOW MODE</code>",
                    "────────────────────",
                    "🟢 <b>No hay órdenes pendientes</b>",
                    "⚡ Las órdenes llenadas pasan rápidamente a historial.",
                ]
                if recent_orders:
                    lines.extend(("", "<b>🕘 Actividad reciente</b>"))
                    for order in recent_orders:
                        icon = "✅" if order.status == "FILLED" else "⏳"
                        lines.append(
                            f"{icon} {_telegram_text(order.city)} · {order.side} {order.outcome}  "
                            f"<code>{order.status}</code> · {order.limit_price:.2f}"
                        )
                return "\n".join(lines)
            header = [
                "<b>🧾 ÓRDENES ABIERTAS · PAPER</b>",
                "<code>🧪 SHADOW MODE</code>",
                "────────────────────",
            ]
            blocks = [
                [
                    f"🔔 <b>{_telegram_text(order.city)}</b> · {order.side} {order.outcome}\n"
                    f"  📦 {order.remaining_shares:.2f} acciones @ 🏷️ {order.limit_price:.2f}"
                ]
                for order in orders
            ]
            return _paginate_telegram_blocks(header, blocks)
        return "Comando no reconocido. Usa <code>/ayuda</code>."

    def health(self) -> dict[str, str | int | float | None]:
        if self.last_success_at is not None:
            state = "ok" if self.last_error is None else "degraded"
        else:
            state = "starting" if self.last_error is None else "degraded"
        paper_cycle_stale = self._paper_cycle_is_stale()
        if self._settings.execution_mode is ExecutionMode.PAPER:
            if self._paper.last_cycle_at is None and self._paper.last_error is None:
                state = "starting"
            elif (
                self._paper.last_error is not None
                or paper_cycle_stale
                or self._paper_restore_error is not None
                or self._paper_checkpoint_error is not None
                or bool(self._settings.paper_forecast_ensemble_enabled and self._paper_forecast_refresh_error)
                or not self._market_stream_connected()
            ):
                state = "degraded"
        recent_signals = self._paper.signals[-500:]
        rejection_reasons = Counter(
            reason for signal in recent_signals if not signal.allowed for reason in signal.reasons
        )
        recent_trades = self._paper.closed_trades[-100:]
        recent_quick_signals = [
            signal for signal in recent_signals if signal.quick_exit_probability is not None
        ]
        average_quick_exit_probability = (
            float(
                sum(
                    (signal.quick_exit_probability for signal in recent_quick_signals),
                    Decimal(0),
                )
                / Decimal(len(recent_quick_signals))
            )
            if recent_quick_signals
            else None
        )
        average_quick_exit_seconds = (
            float(
                sum(
                    (signal.quick_exit_expected_seconds for signal in recent_quick_signals),
                    Decimal(0),
                )
                / Decimal(len(recent_quick_signals))
            )
            if recent_quick_signals
            else None
        )
        average_projected_exit_seconds = (
            float(
                sum(
                    (signal.projected_exit_seconds for signal in recent_signals),
                    Decimal(0),
                )
                / Decimal(len(recent_signals))
            )
            if recent_signals
            else None
        )
        average_detection_delay_seconds = (
            sum(
                signal.detection_delay_seconds
                for signal in recent_signals
                if signal.detection_delay_seconds is not None
            )
            / len(
                [signal for signal in recent_signals if signal.detection_delay_seconds is not None]
            )
            if any(signal.detection_delay_seconds is not None for signal in recent_signals)
            else None
        )
        average_hold_seconds = (
            float(
                sum((trade.hold_seconds for trade in recent_trades), Decimal(0))
                / Decimal(len(recent_trades))
            )
            if recent_trades
            else None
        )
        sorted_hold_seconds = sorted(float(trade.hold_seconds) for trade in recent_trades)
        median_hold_seconds = (
            sorted_hold_seconds[len(sorted_hold_seconds) // 2] if sorted_hold_seconds else None
        )
        p95_hold_seconds = (
            sorted_hold_seconds[int((len(sorted_hold_seconds) - 1) * 0.95)]
            if sorted_hold_seconds
            else None
        )
        active_market_ids = set(self._read_model.markets)
        orphan_position_count = sum(
            market_id not in active_market_ids for market_id in self._paper.positions
        )
        shadow_readiness = self.execution_readiness()
        raw_shadow_blockers = shadow_readiness.get("shadow_live_blockers", [])
        shadow_live_blockers = raw_shadow_blockers if isinstance(raw_shadow_blockers, list) else []
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        fresh_book_count = sum(
            1
            for book in self._book_cache.values()
            if book.synchronized
            and (book.validated_at_ms or book.received_at_ms or book.timestamp_ms) is not None
            and 0
            <= now_ms - int(book.validated_at_ms or book.received_at_ms or book.timestamp_ms or 0)
            <= self._settings.paper_entry_book_max_age_seconds * 1000
        )
        analytics_metrics = self._paper.analytics.metrics()
        weather_source_counts = Counter(
            observation.source for observation in self._weather_cache.values()
        )
        # Follow whichever provider actually holds the fast lane; naming one
        # source here silently blanked these metrics when the lane changed.
        fast_weather_source = (
            self._fast_weather.name if self._fast_weather is not None else None
        )
        fast_weather_lags = [
            max(
                0.0,
                (observation.received_at - observation.observed_at).total_seconds(),
            )
            for observation in self._weather_cache.values()
            if observation.source == fast_weather_source
        ]
        latest_fast_by_station: dict[str, Observation] = {}
        for observation in self._weather_cache.values():
            if observation.source != fast_weather_source:
                continue
            station_id = observation.station_id.upper()
            previous = latest_fast_by_station.get(station_id)
            if previous is None or observation.observed_at > previous.observed_at:
                latest_fast_by_station[station_id] = observation
        twc_fast_pairs = [
            (twc, latest_fast_by_station[station_id])
            for station_id, twc in self._twc_weather_cache.items()
            if station_id in latest_fast_by_station
        ]
        twc_lags = [
            max(0.0, (observation.received_at - observation.observed_at).total_seconds())
            for observation in self._twc_weather_cache.values()
        ]
        blind_stations = self._stations_without_contractual_extrema(datetime.now(UTC))
        _clob_latency = self._clob.latency_stats
        return {
            "status": state,
            "last_success_at": (self.last_success_at.isoformat() if self.last_success_at else None),
            "last_error": self.last_error,
            "paper_last_cycle_at": (
                self._paper.last_cycle_at.isoformat() if self._paper.last_cycle_at else None
            ),
            "paper_last_error": self._paper.last_error,
            "paper_cycle_stale": int(paper_cycle_stale),
            "paper_cycle_ms": self._paper_last_cycle_ms,
            "paper_reaction_latency_ms": self._paper_last_reaction_latency_ms,
            "paper_last_market_update_at": (
                self._paper_last_market_update_at.isoformat()
                if self._paper_last_market_update_at
                else None
            ),
            "paper_market_update_count": self._paper_market_update_count,
            "paper_entries_paused": int(self._paper_entries_paused),
            "paper_recent_signal_count": len(recent_signals),
            "paper_recent_authorized_signal_count": sum(
                int(signal.allowed) for signal in recent_signals
            ),
            "paper_recent_top_rejection_reasons": ",".join(
                f"{reason}:{count}" for reason, count in rejection_reasons.most_common(8)
            ),
            "paper_recent_average_quick_exit_probability": (average_quick_exit_probability),
            "paper_recent_average_expected_seconds_to_99": average_quick_exit_seconds,
            "paper_recent_average_projected_exit_seconds": (average_projected_exit_seconds),
            "paper_recent_average_detection_delay_seconds": (average_detection_delay_seconds),
            "paper_recent_first_mover_signal_count": sum(
                int(signal.first_mover_observation) for signal in recent_signals
            ),
            "paper_recent_first_mover_single_source_count": sum(
                signal.first_mover_tier == "single_source" for signal in recent_signals
            ),
            "paper_recent_first_mover_two_source_count": sum(
                signal.first_mover_tier == "two_source" for signal in recent_signals
            ),
            # Which route actually produced money, not just which route the
            # live signal window happened to catch. Signals are transient and
            # refill on every restart; closed trades are the durable record of
            # what worked, so the entry path is aggregated over them too.
            **_closed_trade_route_counts(self._paper.closed_trades),
            "paper_recent_rapid_exit_bootstrap_count": sum(
                signal.rapid_exit_tier == "bootstrap" for signal in recent_signals
            ),
            "paper_recent_passive_burst_ready_count": sum(
                signal.passive_burst_ready for signal in recent_signals
            ),
            "paper_recent_rapid_exit_confirmed_count": sum(
                signal.rapid_exit_tier in {"confirmed", "first_mover"}
                for signal in recent_signals
            ),
            "paper_recent_closed_trade_count": len(recent_trades),
            "paper_recent_average_hold_seconds": average_hold_seconds,
            "paper_recent_median_hold_seconds": median_hold_seconds,
            "paper_recent_p95_hold_seconds": p95_hold_seconds,
            "paper_recent_exit_0_99_count": sum(
                trade.exit_price == Decimal("0.99") for trade in recent_trades
            ),
            "paper_recent_resolution_win_count": sum(
                trade.reason == "market_resolution_win" for trade in recent_trades
            ),
            "paper_recent_resolution_loss_count": sum(
                trade.reason == "market_resolution_loss" for trade in recent_trades
            ),
            "paper_orphan_position_count": orphan_position_count,
            "paper_calibration_samples": analytics_metrics["calibration_samples"],
            "paper_calibration_brier": analytics_metrics["calibration_brier"],
            "paper_calibration_groups": analytics_metrics["calibration_groups"],
            "paper_execution_model_samples": analytics_metrics["execution_samples"],
            "paper_quick_exit_samples": analytics_metrics["quick_exit_samples"],
            "paper_quick_exit_successes": analytics_metrics["quick_exit_successes"],
            "paper_quick_exit_failures": analytics_metrics["quick_exit_failures"],
            "paper_passive_burst_active_trials": analytics_metrics[
                "passive_active_trials"
            ],
            "paper_passive_burst_trials_started": analytics_metrics[
                "passive_started"
            ],
            "paper_passive_burst_successes": analytics_metrics[
                "passive_successes"
            ],
            "paper_passive_burst_expired": analytics_metrics["passive_expired"],
            "paper_passive_quick_exit_samples": analytics_metrics[
                "passive_quick_exit_samples"
            ],
            "paper_passive_quick_exit_successes": analytics_metrics[
                "passive_quick_exit_successes"
            ],
            "paper_quick_exit_5s_samples": analytics_metrics["quick_exit_5s_samples"],
            "paper_quick_exit_5s_successes": analytics_metrics[
                "quick_exit_5s_successes"
            ],
            "paper_quick_exit_15s_samples": analytics_metrics[
                "quick_exit_15s_samples"
            ],
            "paper_quick_exit_15s_successes": analytics_metrics[
                "quick_exit_15s_successes"
            ],
            "paper_quick_exit_60s_samples": analytics_metrics[
                "quick_exit_60s_samples"
            ],
            "paper_quick_exit_60s_successes": analytics_metrics[
                "quick_exit_60s_successes"
            ],
            "paper_quick_exit_300s_samples": analytics_metrics[
                "quick_exit_300s_samples"
            ],
            "paper_quick_exit_300s_successes": analytics_metrics[
                "quick_exit_300s_successes"
            ],
            "paper_passive_quick_exit_5s_samples": analytics_metrics[
                "passive_quick_exit_5s_samples"
            ],
            "paper_passive_quick_exit_5s_successes": analytics_metrics[
                "passive_quick_exit_5s_successes"
            ],
            "paper_passive_quick_exit_15s_samples": analytics_metrics[
                "passive_quick_exit_15s_samples"
            ],
            "paper_passive_quick_exit_15s_successes": analytics_metrics[
                "passive_quick_exit_15s_successes"
            ],
            "paper_passive_quick_exit_60s_samples": analytics_metrics[
                "passive_quick_exit_60s_samples"
            ],
            "paper_passive_quick_exit_60s_successes": analytics_metrics[
                "passive_quick_exit_60s_successes"
            ],
            "paper_passive_quick_exit_300s_samples": analytics_metrics[
                "passive_quick_exit_300s_samples"
            ],
            "paper_passive_quick_exit_300s_successes": analytics_metrics[
                "passive_quick_exit_300s_successes"
            ],
            "paper_resolution_last_checked_at": (
                self._paper_resolution_last_checked_at.isoformat()
                if self._paper_resolution_last_checked_at
                else None
            ),
            "paper_resolution_error": self._paper_resolution_error,
            "paper_resolution_checked_count": self._paper_resolution_checked_count,
            "paper_resolution_settled_wins": self._paper_resolution_settled_wins,
            "paper_resolution_settled_losses": self._paper_resolution_settled_losses,
            "paper_resolution_closed_unresolved_count": (
                self._paper_resolution_closed_unresolved_count
            ),
            "shadow_live_enabled": int(self._settings.paper_shadow_live_enabled),
            "shadow_live_ready": int(bool(shadow_readiness["ready_for_shadow_live"])),
            "shadow_live_blockers": ",".join(str(item) for item in shadow_live_blockers),
            "paper_anomaly_open_order_count": sum(
                1
                for order in self._paper.orders.values()
                if order.status in {"OPEN", "PARTIAL"}
                and order.limit_price < self._settings.paper_anomaly_entry_ceiling
            ),
            "paper_armed_full_exit_count": sum(
                int(position.exit_order_submitted_at is not None)
                for position in self._paper.positions.values()
            ),
            # The entry-order funnel. A passive bid only earns its keep if it
            # eventually gets hit, and until now the only way to see that it
            # almost never did (5 fills against 268 TTL expiries on the VPS)
            # was to read the order list by hand. The cancel breakdown is what
            # separates "the bid was never hit" from "we pulled it ourselves",
            # which are opposite problems with opposite fixes.
            **_entry_order_funnel(self._paper.orders.values()),
            "paper_market_stream_connected": int(self._market_stream_connected()),
            "paper_market_stream_connections": len(self._market_streams),
            "paper_market_stream_connected_connections": sum(
                int(stream.connected) for stream in self._market_streams
            ),
            "paper_market_stream_reconnects": sum(
                stream.reconnect_count for stream in self._market_streams
            ),
            "paper_market_stream_desync_repairs": sum(
                stream.desync_count for stream in self._market_streams
            ),
            "paper_market_stream_token_count": len(self._market_stream_tokens),
            "paper_market_stream_shard_sizes": ",".join(
                str(len(shard)) for shard in self._market_stream_token_shards
            ),
            "paper_market_stream_error": ",".join(
                sorted({stream.last_error for stream in self._market_streams if stream.last_error})
            )
            or None,
            "paper_market_stream_last_message_at": (
                max(
                    (
                        stream.last_message_at
                        for stream in self._market_streams
                        if stream.last_message_at is not None
                    ),
                    default=None,
                ).isoformat()
                if any(stream.last_message_at is not None for stream in self._market_streams)
                else None
            ),
            "paper_book_cache_count": len(self._book_cache),
            "paper_fresh_book_count": fresh_book_count,
            "paper_stale_or_desynchronized_book_count": (len(self._book_cache) - fresh_book_count),
            "paper_exit_queue_ahead_shares": float(
                sum(
                    (
                        position.exit_queue_ahead_shares
                        for position in self._paper.positions.values()
                    ),
                    Decimal(0),
                )
            ),
            "paper_exit_ready_position_count": sum(
                int(
                    position.best_bid is not None
                    and position.best_bid >= position.exit_order_price
                    and position.exit_bid_depth >= position.shares
                )
                for position in self._paper.positions.values()
            ),
            "paper_book_reconciled_at": (
                self._book_reconciled_at.isoformat() if self._book_reconciled_at else None
            ),
            # Polymarket throttles by queueing rather than returning 429, so a
            # rate problem is invisible to error counters and only shows up as
            # p95 drifting up while `clob_throttled_responses` stays at 0.
            "paper_clob_request_count": _clob_latency["requests"],
            "paper_clob_throttled_responses": _clob_latency["throttled"],
            "paper_clob_latency_samples": _clob_latency["samples"],
            "paper_clob_latency_p50_ms": _clob_latency["p50_ms"],
            "paper_clob_latency_p95_ms": _clob_latency["p95_ms"],
            "paper_clob_latency_max_ms": _clob_latency["max_ms"],
            "paper_weather_refresh_error": self._paper_weather_refresh_error,
            "paper_hot_weather_refresh_error": self._paper_hot_weather_refresh_error,
            "paper_hot_weather_refresh_seconds": (
                self._settings.paper_hot_weather_refresh_seconds
            ),
            "paper_hot_weather_station_count": self._paper_hot_weather_station_count,
            "paper_hot_weather_station_ids": ",".join(
                self._priority_observation_station_ids(datetime.now(UTC))
            ),
            "paper_actionable_station_promotions": (
                self._paper_actionable_station_promotions
            ),
            "paper_forecast_hot_promotion_station_ids": ",".join(
                self._forecast_hot_station_ids(datetime.now(UTC))[
                    : self._settings.paper_forecast_hot_promotion_max_stations
                ]
                if self._settings.paper_forecast_hot_promotion_enabled
                else ()
            ),
            "paper_promoted_station_ids": ",".join(
                sorted(
                    station_id
                    for station_id, expires_at in self._paper_promoted_station_until.items()
                    if expires_at > datetime.now(UTC)
                )
            ),
            "paper_first_mover_secondary_enabled": int(
                self._settings.paper_first_mover_secondary_enabled
            ),
            "paper_first_mover_single_source_enabled": int(
                self._settings.paper_first_mover_single_source_enabled
            ),
            "paper_first_mover_single_source_open_count": sum(
                position.first_mover_tier == "single_source"
                for position in self._paper.positions.values()
            ),
            "paper_first_mover_two_source_open_count": sum(
                position.first_mover_tier == "two_source"
                for position in self._paper.positions.values()
            ),
            "paper_primary_source_required": int(
                self._settings.paper_require_primary_source_confirmation
            ),
            "paper_primary_source_refresh_error": (self._paper_primary_source_refresh_error),
            # Stopwatches on the contractual confirmation path, which measured
            # ~14 minutes behind the observation and is what actually gates
            # entry. trigger = how long a new report waits before its
            # confirmation is fetched; fetch = how long that request takes;
            # page_lag = how old the contractual page's own newest row already
            # is when it answers. Only the first two are ours to fix.
            "paper_primary_source_trigger_delay_seconds": _average(
                self._primary_source_trigger_delays
            ),
            "paper_primary_source_trigger_delay_max_seconds": (
                max(self._primary_source_trigger_delays, default=None)
            ),
            "paper_primary_source_fetch_ms": _average(self._primary_source_fetch_ms),
            "paper_primary_source_fetch_max_ms": (
                max(self._primary_source_fetch_ms, default=None)
            ),
            "paper_primary_source_page_lag_seconds": _average(
                self._primary_source_page_lags
            ),
            "paper_primary_source_page_lag_max_seconds": (
                max(self._primary_source_page_lags, default=None)
            ),
            # The average and the max both scale with the station's reporting
            # cadence: fetching at an arbitrary moment finds the newest row
            # about half a reporting interval old, so an hourly station averages
            # ~30 min here with nothing wrong. The MINIMUM is the one that
            # isolates real publication delay -- it is the case where we fetched
            # right after a new row appeared, so whatever remains is the
            # provider being late rather than us waiting out the cadence.
            "paper_primary_source_page_lag_min_seconds": (
                min(self._primary_source_page_lags, default=None)
            ),
            "paper_primary_source_pending_confirmations": len(
                self._primary_source_marked_at
            ),
            "paper_primary_source_last_success_at": (
                self._paper_primary_source_last_success_at.isoformat()
                if self._paper_primary_source_last_success_at
                else None
            ),
            "paper_primary_source_http_requests": (self._primary_weather.request_count),
            "paper_primary_source_station_count": (self._paper_primary_source_station_count),
            "paper_primary_source_cache_count": len(self._primary_extrema_cache),
            "paper_primary_source_disagreement_count": (
                self._paper_primary_source_disagreement_count
            ),
            "paper_quarantined_station_ids": (self._settings.paper_quarantined_station_ids),
            "paper_fast_weather_enabled": int(self._fast_weather is not None),
            "paper_fast_weather_refresh_error": (self._paper_fast_weather_refresh_error),
            "paper_fast_weather_last_refresh_at": (
                self._fast_weather_refreshed_at.isoformat()
                if self._fast_weather_refreshed_at
                else None
            ),
            "paper_fast_weather_http_requests": (
                self._fast_weather.request_count if self._fast_weather is not None else 0
            ),
            "paper_fast_weather_station_count": (self._paper_fast_weather_station_count),
            "paper_fast_weather_effective_interval_seconds": (
                self._paper_fast_weather_effective_interval_seconds
            ),
            "paper_fast_weather_average_observation_lag_seconds": (
                sum(fast_weather_lags) / len(fast_weather_lags) if fast_weather_lags else None
            ),
            "paper_weather_source_counts": ",".join(
                f"{source}:{count}" for source, count in weather_source_counts.most_common()
            ),
            "mirror_enabled": 0,
            **(self._distribution.metrics() if self._distribution is not None else {"dist_enabled": 0}),
            "paper_sizing_level": self._paper.sizing_level,
            "paper_sizing_multiplier": float(self._paper.sizing_ladder_multiplier()),
            "paper_sizing_consecutive_wins": self._paper.sizing_consecutive_wins,
            "paper_weather_cache_count": len(self._weather_cache),
            "paper_recent_history_station_count": len(self._recent_extremes_cache),
            "paper_recent_history_refreshed_at": (
                self._recent_history_refreshed_at.isoformat()
                if self._recent_history_refreshed_at
                else None
            ),
            "paper_recent_history_refresh_error": self._recent_history_refresh_error,
            "paper_weather_cache_restored_count": self._weather_cache_restored_count,
            "paper_weather_cache_last_saved_at": (
                self._weather_cache_last_saved_at.isoformat()
                if self._weather_cache_last_saved_at
                else None
            ),
            "paper_fast_weather_source": (
                self._fast_weather.name if self._fast_weather is not None else None
            ),
            "paper_fast_weather_daily_request_budget": (
                self._fast_weather.daily_request_budget
                if self._fast_weather is not None
                else None
            ),
            "paper_verified_source_count": self._paper_verified_source_count,
            "paper_unverified_source_count": self._paper_unverified_source_count,
            "paper_blind_station_ids": ",".join(blind_stations),
            "paper_blind_station_count": len(blind_stations),
            "paper_nws_enabled": int(self._nws_weather is not None),
            "paper_nws_station_count": self._paper_nws_station_count,
            "paper_nws_extrema_cache_count": len(self._nws_extrema_cache),
            "paper_nws_refresh_error": self._paper_nws_refresh_error,
            "paper_nws_last_refresh_at": (
                self._paper_nws_last_refresh_at.isoformat()
                if self._paper_nws_last_refresh_at is not None
                else None
            ),
            "paper_intl_timeseries_enabled": int(
                self._weather_gov_timeseries is not None
            ),
            "paper_intl_timeseries_station_count": (
                self._paper_intl_timeseries_station_count
            ),
            "paper_intl_timeseries_priority_station_count": (
                self._paper_intl_timeseries_priority_station_count
            ),
            "paper_intl_timeseries_extrema_cache_count": len(
                self._intl_timeseries_extrema_cache
            ),
            "paper_intl_timeseries_refresh_error": (
                self._paper_intl_timeseries_refresh_error
            ),
            "paper_intl_timeseries_last_refresh_at": (
                self._paper_intl_timeseries_last_refresh_at.isoformat()
                if self._paper_intl_timeseries_last_refresh_at is not None
                else None
            ),
            "paper_hot_weather_window_station_count": (
                self._paper_hot_weather_window_station_count
            ),
            "paper_publish_rhythm_station_count": sum(
                1
                for minutes in self._publish_minutes.values()
                if len(minutes) >= self._settings.paper_hot_weather_window_min_samples
            ),
            "paper_hko_enabled": int(self._hko is not None),
            "paper_hko_refresh_error": self._paper_hko_refresh_error,
            "paper_hko_request_count": self._hko.request_count if self._hko is not None else 0,
            "paper_hko_last_refresh_at": (
                self._paper_hko_last_refresh_at.isoformat()
                if self._paper_hko_last_refresh_at is not None
                else None
            ),
            "paper_twc_weather_enabled": int(self._twc_weather is not None),
            "paper_twc_weather_refresh_error": self._paper_twc_weather_refresh_error,
            "paper_twc_weather_last_refresh_at": (
                self._twc_weather_refreshed_at.isoformat()
                if self._twc_weather_refreshed_at
                else None
            ),
            "paper_twc_weather_http_requests": (
                self._twc_weather.request_count if self._twc_weather is not None else 0
            ),
            "paper_twc_weather_http_successes": (
                self._twc_weather.success_count if self._twc_weather is not None else 0
            ),
            "paper_twc_weather_http_failures": (
                self._twc_weather.failure_count if self._twc_weather is not None else 0
            ),
            "paper_twc_weather_station_count": self._paper_twc_weather_station_count,
            "paper_twc_weather_cache_count": len(self._twc_weather_cache),
            "paper_twc_weather_effective_interval_seconds": (
                self._paper_twc_weather_effective_interval_seconds
            ),
            "paper_twc_weather_daily_request_budget": self._settings.twc_daily_request_budget,
            "paper_twc_average_observation_lag_seconds": (
                sum(twc_lags) / len(twc_lags) if twc_lags else None
            ),
            "paper_synoptic_enabled": int(self._synoptic_weather is not None),
            "paper_synoptic_refresh_error": self._paper_synoptic_refresh_error,
            "paper_synoptic_http_requests": (
                self._synoptic_weather.request_count
                if self._synoptic_weather is not None
                else 0
            ),
            "paper_synoptic_http_successes": (
                self._synoptic_weather.success_count
                if self._synoptic_weather is not None
                else 0
            ),
            "paper_synoptic_http_failures": (
                self._synoptic_weather.failure_count
                if self._synoptic_weather is not None
                else 0
            ),
            "paper_synoptic_station_count": self._paper_synoptic_station_count,
            "paper_synoptic_covered_station_count": self._paper_synoptic_covered_station_count,
            "paper_checkwx_corroboration_enabled": int(
                self._checkwx_corroboration is not None
            ),
            "paper_checkwx_corroboration_refresh_error": (
                self._paper_checkwx_corroboration_refresh_error
            ),
            "paper_checkwx_corroboration_http_requests": (
                self._checkwx_corroboration.request_count
                if self._checkwx_corroboration is not None
                else 0
            ),
            "paper_checkwx_corroboration_station_count": (
                self._paper_checkwx_corroboration_station_count
            ),
            "paper_checkwx_corroboration_covered_station_count": (
                self._paper_checkwx_corroboration_covered_station_count
            ),
            "paper_checkwx_corroboration_effective_interval_seconds": (
                self._paper_checkwx_corroboration_effective_interval_seconds
            ),
            "paper_checkwx_corroboration_priority_station_count": (
                self._paper_checkwx_corroboration_priority_station_count
            ),
            "paper_twc_fast_compared_station_count": len(twc_fast_pairs),
            "paper_twc_fast_temperature_match_count": sum(
                int(twc.temperature_celsius == fast.temperature_celsius)
                for twc, fast in twc_fast_pairs
            ),
            "paper_weather_bootstrap_station_count": (self._paper_weather_bootstrap_station_count),
            "paper_weather_incremental_station_count": (
                self._paper_weather_incremental_station_count
            ),
            "paper_forecast_refresh_error": self._paper_forecast_refresh_error,
            "paper_forecast_refresh_ms": self._paper_forecast_refresh_ms,
            "paper_forecast_http_requests": self._forecast.request_attempt_count,
            "paper_forecast_http_retries": self._forecast.retry_count,
            "paper_forecast_http_successes": self._forecast.successful_response_count,
            "paper_forecast_model_locations_requested": (self._forecast.requested_model_locations),
            "paper_forecast_weighted_calls_today": (self._forecast.weighted_calls_today),
            "paper_forecast_daily_weighted_budget": (
                self._settings.open_meteo_daily_weighted_call_budget
            ),
            "paper_forecast_full_refresh_cost": self._forecast_full_refresh_cost,
            "paper_race_log_recorded": (
                self._race_log.recorded if self._race_log is not None else 0
            ),
            "paper_race_log_with_fresh_book": (
                self._race_log.with_fresh_book if self._race_log is not None else 0
            ),
            "paper_race_log_delayed_books": (
                self._race_log.delayed_books if self._race_log is not None else 0
            ),
            "paper_race_log_with_ask_le_097": (
                self._race_log.with_ask_at_097 if self._race_log is not None else 0
            ),
            "paper_tgftp_cycle_enabled": int(self._tgftp_cycle is not None),
            "paper_tgftp_cycle_rows": self._paper_tgftp_cycle_rows,
            "paper_tgftp_cycle_requests": (
                self._tgftp_cycle.request_count if self._tgftp_cycle else 0
            ),
            "paper_tgftp_cycle_megabytes": (
                round(self._tgftp_cycle.bytes_read / 1_000_000, 2)
                if self._tgftp_cycle
                else 0
            ),
            "paper_tgftp_cycle_error": self._paper_tgftp_cycle_error,
            "paper_tgftp_cycle_last_poll_at": (
                self._paper_tgftp_cycle_last_poll_at.isoformat()
                if self._paper_tgftp_cycle_last_poll_at
                else None
            ),
            "paper_nbm_enabled": int(self._nbm is not None),
            "paper_nbm_cycle": (
                self._nbm.cycle.isoformat()
                if self._nbm is not None and self._nbm.cycle is not None
                else None
            ),
            "paper_nbm_station_count": len(self._nbm_forecast_cache),
            "paper_nbm_fallback_in_use_count": sum(
                1
                for key in self._nbm_forecast_cache
                if self._nbm_fallback_in_use(key, datetime.now(UTC))
            ),
            "paper_nbm_download_count": (
                self._nbm.download_count if self._nbm is not None else 0
            ),
            "paper_nbm_downloaded_megabytes": (
                round(self._nbm.downloaded_bytes / 1_000_000, 1)
                if self._nbm is not None
                else 0
            ),
            "paper_nbm_refresh_error": self._paper_nbm_refresh_error,
            "paper_nbm_last_rebuild_at": (
                self._paper_nbm_last_rebuild_at.isoformat()
                if self._paper_nbm_last_rebuild_at is not None
                else None
            ),
            "paper_forecast_effective_refresh_seconds": round(
                self._forecast_refresh_interval_seconds(datetime.now(UTC)), 1
            ),
            "paper_forecast_parse_failures": (self._forecast.station_parse_failure_count),
            "paper_forecast_last_skipped_stations": ",".join(
                sorted(self._forecast.last_station_errors)
            ),
            "paper_discovered_market_count": self._paper_discovered_market_count,
            "paper_prepared_market_count": self._paper_prepared_market_count,
            "paper_candidate_count": self._paper_candidate_count,
            "paper_entry_inputs_revision": self._paper_entry_inputs_revision,
            "paper_full_entry_sweep_count": self._paper_full_entry_sweep_count,
            "paper_targeted_entry_sweep_count": (self._paper_targeted_entry_sweep_count),
            "paper_targeted_entry_candidate_count": (self._paper_targeted_entry_candidate_count),
            "paper_maintenance_sweep_count": self._paper_maintenance_sweep_count,
            "paper_station_count": self._paper_station_count,
            "paper_weather_station_count": self._paper_weather_station_count,
            "paper_forecast_station_count": self._paper_forecast_station_count,
            "paper_forecast_member_count_min": min(
                (item.member_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_forecast_member_count_max": max(
                (item.member_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_forecast_model_count_min": min(
                (item.model_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_forecast_model_count_max": max(
                (item.model_count for item in self._forecast_cache.values()),
                default=0,
            ),
            "paper_persistence_queue_depth": self._paper_persistence_queue.qsize(),
            "paper_persistence_queue_capacity": (
                self._settings.paper_persistence_queue_max_batches
            ),
            "paper_persistence_dropped_batches": (self._paper_persistence_dropped_batches),
            "paper_persistence_error": self._paper_persistence_error,
            "paper_code_revision": self._code_revision,
            "paper_profile_revision": self._paper_profile_revision,
            "paper_journal_error": self._paper_journal_error,
            "paper_restore_error": self._paper_restore_error,
            "paper_local_checkpoint_error": self._paper_checkpoint_error,
            "paper_last_local_checkpoint_at": (
                self._paper_last_local_checkpoint_at.isoformat()
                if self._paper_last_local_checkpoint_at is not None else None
            ),
            "paper_forecast_enabled": int(self._settings.paper_forecast_ensemble_enabled),
            "paper_last_persisted_at": (
                self._paper_last_persisted_at.isoformat() if self._paper_last_persisted_at else None
            ),
            "paper_persistence_ms": self._paper_last_persistence_ms,
            "paper_persisted_signals": self._paper_last_persisted_signals,
        }
