"""Pure text and statistics helpers for Telegram and diagnostics."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import datetime
from decimal import Decimal
from html import escape
from urllib.parse import quote

from weather_trader.domain.models import DiscoveredMarket
from weather_trader.paper import PaperClosedTrade, PaperOrder, PaperPosition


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


def _closed_trade_route_counts(trades: Sequence[PaperClosedTrade]) -> dict[str, str | int | float | None]:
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
