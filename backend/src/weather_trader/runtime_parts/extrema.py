"""Daily extremes per station, contract view and secondary view."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from weather_trader.domain.models import Observation, ResolutionSpec
from weather_trader.paper import PaperPosition, StationExtrema
from weather_trader.runtime_parts.formatting import _short_duration, _telegram_text
from weather_trader.runtime_parts.limits import _MISSING
from weather_trader.runtime_parts.state import RuntimeState
from weather_trader.signals.temperature_market import celsius_to_unit
from weather_trader.weather import AviationWeatherProvider
from weather_trader.weather.hko import HKO_STATION_ID, HkoObservationProvider
from weather_trader.weather.metar_settlement import routine_metar_temperature


class ExtremaLayer(RuntimeState):
    """Daily extremes per station, contract view and secondary view."""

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
