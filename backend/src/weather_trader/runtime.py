from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine, Sequence
from datetime import UTC, datetime
from typing import Any

from weather_trader.config import ExecutionMode
from weather_trader.runtime_parts.batches import _PaperPersistenceBatch
from weather_trader.runtime_parts.distribution_lane import DistributionLaneRuntimeLayer
from weather_trader.runtime_parts.formatting import (
    _average,
    _bot_win_probability_line,
    _entry_order_funnel,
    _paginate_telegram_blocks,
    _position_fair_pnl,
)
from weather_trader.runtime_parts.limits import (
    _SHUTDOWN_CLIENT_TIMEOUT_SECONDS,
    _SHUTDOWN_PERSISTENCE_DRAIN_SECONDS,
    _SHUTDOWN_PERSISTENCE_TASK_SECONDS,
    _SHUTDOWN_STREAM_TIMEOUT_SECONDS,
    _SHUTDOWN_TASK_TIMEOUT_SECONDS,
)
from weather_trader.runtime_parts.paper_loop import PaperLoopLayer

__all__ = [
    "DiscoveryRuntime",
    "_PaperPersistenceBatch",
    "_average",
    "_bot_win_probability_line",
    "_entry_order_funnel",
    "_paginate_telegram_blocks",
    "_position_fair_pnl",
]

logger = logging.getLogger("weather_trader.runtime")


class DiscoveryRuntime(PaperLoopLayer, DistributionLaneRuntimeLayer):
    """Keeps the read model and PostgreSQL audit store synchronized with Gamma."""

    async def start(self) -> None:
        if self._tasks:
            return
        if self._settings.execution_mode is ExecutionMode.PAPER:
            await self._restore_paper()
            await self._restore_weather_cache(datetime.now(UTC))
            if self._study is not None:
                await self._study.restore(datetime.now(UTC))
                self._on_crossing = self._begin_study
                self._tasks.append(asyncio.create_task(
                    self._run_study_clock(), name="weather-confirmation-comparison"
                ))
                self._tasks.append(asyncio.create_task(
                    self._run_study_settlement(), name="weather-confirmation-resolution"
                ))
            if self._race_log is not None:
                self._tasks.append(asyncio.create_task(
                    self._run_measurement_writes(), name="weather-measurement-writer"
                ))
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
        self._tasks.append(asyncio.create_task(
            self._run_source_retries(), name="weather-resolution-source-retries"
        ))
        if self._settings.execution_mode is ExecutionMode.PAPER:
            self._tasks.append(asyncio.create_task(
                self._run_fast_discovery(), name="weather-recent-markets"
            ))
            if self._settings.paper_hot_weather_window_enabled:
                self._tasks.append(asyncio.create_task(
                    self._run_official_followup(), name="weather-official-followup"
                ))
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
            if self._settings.paper_probabilistic_entry_enabled or self._distribution is not None:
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
            self._tasks.append(asyncio.create_task(
                self._run_book_refresh(), name="weather-book-reconciliation"
            ))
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
        await self._save_measurements()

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
            interval = self._settings.discovery_interval_seconds
            await asyncio.sleep(min(interval, 15) if self.last_error else interval)
