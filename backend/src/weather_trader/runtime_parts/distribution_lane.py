"""Optional distribution lane (disabled by default)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal

from weather_trader.paper.distribution import BinMarket, DistLedger, register_station_zone
from weather_trader.runtime_parts.forecasts import ForecastsLayer

logger = logging.getLogger("weather_trader.runtime")


class DistributionLaneRuntimeLayer(ForecastsLayer):
    """Optional distribution lane (disabled by default)."""

    _distribution_bias_refreshed_at: datetime | None = None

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
                bias_max = max(-cap, min(cap, sum(max_errors, Decimal(0)) / len(max_errors)))
                bias_min = max(-cap, min(cap, sum(min_errors, Decimal(0)) / len(min_errors)))
                self._distribution.station_bias[station_id] = (bias_max, bias_min)
                learned += 1
            await asyncio.sleep(0.2)
        self._distribution_bias_refreshed_at = now
        logger.info("Station bias learned for %d stations", learned)

    async def _run_distribution(self) -> None:
        assert self._distribution is not None
        cycles = 0
        self._distribution_bias_refreshed_at = None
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
            except Exception as exc:
                self._distribution.last_error = type(exc).__name__
                logger.exception("Distribution lane cycle failed")
            await asyncio.sleep(float(self._settings.distribution_poll_seconds))

    def distribution_snapshot(self) -> dict[str, object]:
        if self._distribution is None:
            return {"enabled": False}
        return {"enabled": True, **self._distribution.metrics(), **self._distribution.ledger.snapshot()}

    def mirror_snapshot(self) -> dict[str, object]:
        return {"enabled": False}
