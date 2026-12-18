"""The /healthz payload."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from weather_trader.config import ExecutionMode
from weather_trader.domain.models import Observation
from weather_trader.runtime_parts.forecasts import ForecastsLayer
from weather_trader.runtime_parts.formatting import (
    _average,
    _closed_trade_route_counts,
    _entry_order_funnel,
)
from weather_trader.runtime_parts.shadow_execution import ShadowExecutionLayer


class HealthLayer(ForecastsLayer, ShadowExecutionLayer):
    """The /healthz payload."""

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
                or self._weather.quota.blocked_seconds > 0
                or bool(self._settings.paper_forecast_ensemble_enabled and self._paper_forecast_refresh_error)
                or not self._market_stream_connected()
            ):
                state = "degraded"
        recent_signals = self._paper.signals[-500:]
        last_stream_message = max(
            (s.last_message_at for s in self._market_streams if s.last_message_at is not None),
            default=None,
        )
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
            and self._stream_ready_for(book.token_id)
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
            "paper_reactor_wait_ms": self._paper_reactor_wait_ms,
            "paper_reactor_coalesce_ms": self._settings.paper_market_reactor_coalesce_ms,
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
            "paper_stream_last_disconnect": ",".join(
                f"{index}={stream.last_disconnect}@{stream.last_disconnect_at.isoformat()}"
                for index, stream in enumerate(self._market_streams, 1)
                if stream.last_disconnect and stream.last_disconnect_at
            ) or None,
            "paper_stream_snapshot_retries": sum(
                stream.subscriptions.snapshot_retries for stream in self._market_streams
            ),
            "paper_market_stream_desync_repairs": sum(
                stream.desync_count for stream in self._market_streams
            ),
            "paper_stream_added_tokens": sum(
                stream.subscriptions.added for stream in self._market_streams
            ),
            "paper_stream_removed_tokens": sum(
                stream.subscriptions.removed for stream in self._market_streams
            ),
            "paper_stream_resubscriptions": sum(
                stream.subscriptions.rebuilt for stream in self._market_streams
            ),
            "paper_stream_awaiting_snapshot": sum(
                len(stream.subscriptions.waiting) for stream in self._market_streams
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
                last_stream_message.isoformat() if last_stream_message is not None else None
            ),
            "paper_book_cache_count": len(self._book_cache),
            "paper_ambiguous_token_count": len(self._market_index.duplicate_tokens)
            if self._market_index is not None else 0,
            "paper_book_refresh_error": self._book_refresh_error,
            "paper_book_refresh_ms": self._book_refresh_ms,
            "paper_book_metadata_count": len(self._book_metadata),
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
            "paper_sources_waiting_for_date": len(self._sources_waiting_for_date),
            "discovery_recent_interval_seconds": self._settings.discovery_recent_interval_seconds,
            "discovery_recent_scans": self._discovery_recent_count,
            "discovery_recent_at": (
                self._discovery_recent_at.isoformat() if self._discovery_recent_at else None
            ),
            "discovery_recent_error": self._discovery_recent_error,
            "discovery_new_market_notices": self._discovery_notice_count,
            "discovery_markets_added_early": self._discovery_added_count,
            "discovery_source_recoveries": self._discovery_recovered_count,
            "discovery_retry_error": self._discovery_retry_error,
            "paper_projection_hits": self._projections.hits,
            "paper_projection_misses": self._projections.misses,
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
            "paper_official_followups": self._official_refreshes,
            "paper_awc_requests_last_minute": self._weather.quota.last_minute,
            "paper_awc_blocked_seconds": self._weather.quota.blocked_seconds,
            "paper_awc_retry_seconds": self._weather.quota.weather_retry_seconds,
            "paper_awc_http_429_count": self._weather.quota.rate_limits,
            "paper_awc_deferred_weather": self._weather.quota.deferred_weather,
            "paper_awc_deferred_verifications": self._weather.quota.deferred,
            "paper_official_followup_error": self._official_error,
            "paper_official_pending": len(self._pending_official),
            "paper_race_log_historical": self._race_log.historical if self._race_log else 0,
            "paper_race_log_write_error": self._race_log.write_error if self._race_log else None,
            "paper_confirmation_study_ready": int(self._study is not None and self._study.ready),
            "paper_confirmation_study_trials": len(self._study.rows) if self._study else 0,
            "paper_confirmation_study_error": self._study.error if self._study else None,
            "paper_confirmation_resolution_error": self._study.resolution_error if self._study else None,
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
