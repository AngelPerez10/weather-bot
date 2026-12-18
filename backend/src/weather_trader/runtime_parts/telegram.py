"""Telegram notifications, daily summary and commands."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from zoneinfo import ZoneInfo

from weather_trader.runtime_parts.formatting import (
    _bot_win_probability_line,
    _diag_seconds,
    _paginate_telegram_blocks,
    _paper_trade_reason,
    _polymarket_event_href,
    _position_exit_status,
    _position_fair_pnl,
    _position_is_sealed,
    _position_market_probability_line,
    _position_risk_line,
    _rejection_reason_text,
    _short_duration,
    _telegram_text,
)
from weather_trader.runtime_parts.health import HealthLayer


class TelegramLayer(HealthLayer):
    """Telegram notifications, daily summary and commands."""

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
                (f"⏱ Ciclo <code>{milliseconds('paper_cycle_ms')}</code>"
                f"  ·  reacción <code>{milliseconds('paper_reaction_latency_ms')}</code>"),
                (f"🎛 Mercados <code>{integer('paper_discovered_market_count')}</code>"
                f"  ·  candidatos <code>{integer('paper_candidate_count')}</code>"),
                "",
                "<b>📡 MERCADO</b>",
                (f"🔌 WebSocket <code>{connected}/{expected}</code>"
                f"  ·  reconexiones <code>{integer('paper_market_stream_reconnects')}</code>"),
                (f"📚 Libros <code>{integer('paper_fresh_book_count')}</code> frescos"
                f"  ·  <code>{integer('paper_stale_or_desynchronized_book_count')}</code> rancios"),
                f"🔧 Reparaciones desync <code>{integer('paper_market_stream_desync_repairs')}</code>",
                (f"🌐 CLOB p50 <code>{milliseconds('paper_clob_latency_p50_ms')}</code>"
                f"  ·  p95 <code>{milliseconds('paper_clob_latency_p95_ms')}</code>"),
                (
                    f"✅ Sin throttling ({integer('paper_clob_request_count')} peticiones)"
                    if throttled == 0
                    else f"🔴 Throttled ×{throttled}"
                ),
                "",
                "<b>🌡 CLIMA</b>",
                (f"🔥 Carril caliente <code>{integer('paper_hot_weather_station_count')}</code>"
                f"  ·  estaciones <code>{integer('paper_weather_station_count')}</code>"),
                (f"⚡ Disparo contractual "
                f"<code>{_diag_seconds(number('paper_primary_source_trigger_delay_seconds'))}</code>"),
                (f"📄 Retraso mínimo de página "
                f"<code>{_diag_seconds(number('paper_primary_source_page_lag_min_seconds'))}</code>"),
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
                (f"🔔 Señales <code>{integer('paper_recent_signal_count')}</code>"
                f"  ·  autorizadas <code>{integer('paper_recent_authorized_signal_count')}</code>"),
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
                (f"📥 Cola <code>{queue_depth}/{queue_capacity}</code>"
                f"  ·  descartados <code>{integer('paper_persistence_dropped_batches')}</code>"),
                "",
                (f"🧾 <b>Historial</b>  {integer('paper_closed_trade_count')} cerradas"
                f"  ·  ✅ {integer('paper_closed_trade_win_count')} ganadas"),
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
                (f"📦 <b>{len(positions)}</b> abiertas"
                f"  ·  🔥 <code>${deployed:.2f}</code> desplegado"),
                (f"{'🟢' if open_pnl >= 0 else '🔴'} <b>P&amp;L abierto</b>"
                f"  <code>{open_pnl:+.2f}</code>  (<code>{open_pct:+.1f}%</code>)"),
                f"🔒 <b>Selladas</b>  {sealed_count}/{len(positions)}"
                + (f"  ·  ⚠️ <b>stop activo</b>  {stopping}" if stopping else ""),
                *(
                    (
                        (f"🪜 <b>Escalera</b> nivel {self._paper.sizing_level}"
                        f" (×{self._paper.sizing_ladder_multiplier():.2f})"
                        f"  ·  racha {self._paper.sizing_consecutive_wins}/{self._settings.paper_sizing_ladder_step_wins}"),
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
                        (f"{pnl_icon} <b>{fair_pnl:+.2f}</b>"
                        f" (<code>{pnl_pct:+.1f}%</code>) a valor de mercado"
                        f"  ·  {position.shares:.2f} acciones @ {position.average_entry:.2f}"),
                        *((air_pocket_line,) if air_pocket_line else ()),
                        _position_market_probability_line(position),
                        _bot_win_probability_line(
                            position.model_probability, sealed=_position_is_sealed(position)
                        ),
                        _position_risk_line(position, now),
                        *self._cached_position_observation_text(position, now),
                        (f"📤 Vendiendo a {position.exit_order_price:.2f}"
                        f"  ·  comprador real ahora {best_bid} ({buyer_status})"
                        f"  ·  cola delante {position.exit_queue_ahead_shares:.2f}"),
                        (f"⏱ {_short_duration((now - position.opened_at).total_seconds())}"
                        f"  ·  {_telegram_text(_position_exit_status(position.exit_status))}"),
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
                (f"⏭ Saltadas: caro {m['dist_skipped_price']} · poco retorno {m['dist_skipped_return']}"
                f" · profundidad {m['dist_skipped_depth']} · presupuesto {m['dist_skipped_budget']}"),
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
                    (f"🔔 <b>{_telegram_text(order.city)}</b> · {order.side} {order.outcome}\n"
                    f"  📦 {order.remaining_shares:.2f} acciones @ 🏷️ {order.limit_price:.2f}")
                ]
                for order in orders
            ]
            return _paginate_telegram_blocks(header, blocks)
        return "Comando no reconocido. Usa <code>/ayuda</code>."
