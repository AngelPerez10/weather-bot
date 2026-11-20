from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StationType(StrEnum):
    ICAO = "ICAO"
    WMO = "WMO"
    PWS = "PWS"
    OTHER = "OTHER"
    UNKNOWN = "UNKNOWN"


# Station id of every Hong Kong Observatory market. Deliberately not an ICAO code:
# those contracts name the Observatory's own climatological station, not the
# airport, so it is the one three-letter id the trading path must accept.
HKO_STATION_ID = "HKO"


class RoundingMethod(StrEnum):
    NEAREST_INTEGER = "nearest_integer"
    FLOOR = "floor"
    CEILING = "ceiling"
    REPORTED_INTEGER = "reported_integer"
    UNKNOWN = "unknown"


class TradeStatus(StrEnum):
    NO_TRADE = "NO_TRADE"
    RESEARCH_ONLY = "RESEARCH_ONLY"


class Outcome(BaseModel):
    model_config = ConfigDict(frozen=True)
    label: str
    token_id: str


class DiscoveredMarket(BaseModel):
    model_config = ConfigDict(frozen=True)
    market_id: str
    condition_id: str
    event_id: str
    event_slug: str = ""
    slug: str
    question: str
    description: str
    resolution_source: str | None
    outcomes: tuple[Outcome, ...]
    liquidity: Decimal | None = None
    volume: Decimal | None = None
    # Lifetime volume rewards a market's age as much as its current activity.
    # Trading-day liquidity is uneven enough that the busiest 10% of markets
    # carry roughly two-thirds of all 24h volume while over a tenth of
    # markets see none at all -- this is what actually predicts whether an
    # exit fills in seconds or sits waiting, so entry ranking needs it
    # specifically rather than the all-time total.
    volume_24hr: Decimal | None = None
    taker_fee_rate: Decimal | None = Field(default=None, ge=0, le=1)
    closes_at: datetime | None = None
    restricted: bool
    accepting_orders: bool
    rule_hash: str
    status: TradeStatus
    no_trade_reasons: tuple[str, ...] = ()


class ResolutionSpec(BaseModel):
    """Validated interpretation of immutable market rules, never an assumption."""

    model_config = ConfigDict(frozen=True)
    market_id: str
    city: str | None = None
    station_name: str | None = None
    station_id: str | None = None
    station_type: StationType = StationType.UNKNOWN
    resolution_source: str | None = None
    timezone: str | None = None
    local_date: date | None = None
    unit: str | None = None
    rounding_method: RoundingMethod = RoundingMethod.UNKNOWN
    observation_window_start: datetime | None = None
    observation_window_end: datetime | None = None
    official_daily_report_required: bool = False
    # Some markets settle off the resolution page's "Show Hourly Data" view
    # rather than every row it publishes. A modern ASOS station streams a
    # reading every five minutes, and those interim rows routinely run a whole
    # degree above/below the official hourly report -- so treating them as the
    # day's extreme claims a certainty the contract never offered.
    hourly_data_only: bool = False
    # Set when the same rules text demands BOTH an official daily report and the
    # "Show Hourly Data" view -- two clauses that pick different rows and can
    # settle opposite sides of a rounding boundary. The engine then refuses to
    # let a non-contractual feed seal the market and widens the monotonic
    # clearance it needs, rather than trusting a p=0.999 label the rules do not
    # actually support.
    resolution_basis_conflict: bool = False
    # Nov 2026 wording: the market settles on the *routine* METAR reports the
    # Aviation Weather Center publishes, reading the T-group remark in tenths
    # (the whole-degree body group only when the remark is missing). SPECI
    # never counts, nor does any five-minute sensor row. The runtime must then
    # build both the contractual and the comparison extrema from those rows
    # alone, or a SPECI/interim reading fabricates an extreme the contract
    # never sees (the Austin 2026-08-31 shape).
    routine_metar_only: bool = False
    confidence: Decimal = Field(default=Decimal(0), ge=0, le=1)
    ambiguities: tuple[str, ...] = ()
    trade_allowed: bool = False
    original_rules: str
    rules_hash: str


class Observation(BaseModel):
    station_id: str
    observed_at: datetime
    received_at: datetime
    temperature_original: Decimal
    original_unit: str
    temperature_celsius: Decimal
    source: str
    provider_received_at: datetime | None = None
    source_first_received_at: datetime | None = None
    report_type: str | None = None
    raw_report: str | None = None
    quality_flags: tuple[str, ...] = ()
    corrected: bool = False
    # True when this row is an official hourly/scheduled report rather than an
    # interim five-minute sensor reading, i.e. the rows the resolution page's
    # "Show Hourly Data" view keeps. None means the feed cannot tell, which
    # fails closed for markets that settle on the hourly view.
    hourly_report: bool | None = None


class StationMetadata(BaseModel):
    station_id: str
    name: str
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    elevation_meters: Decimal | None = None
    source: str | None = None


class TemperatureDistribution(BaseModel):
    model_config = ConfigDict(frozen=True)
    generated_at: datetime
    station_id: str
    probabilities: dict[int, Decimal]
    probability_no_further_increase: Decimal
    probability_increase_1_or_more: Decimal
    probability_increase_2_or_more: Decimal
    model_version: str
    data_freshness_seconds: int
    confidence: Decimal = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_probability_mass(self) -> TemperatureDistribution:
        if not self.probabilities or any(
            probability < 0 for probability in self.probabilities.values()
        ):
            raise ValueError(
                "Temperature probabilities must be non-negative and non-empty"
            )
        if abs(sum(self.probabilities.values(), Decimal(0)) - Decimal(1)) > Decimal(
            "0.000001"
        ):
            raise ValueError("Temperature probabilities must sum to one")
        return self
