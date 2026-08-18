"""SQLAlchemy metadata for all durable domain records; migrations own DDL changes."""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
)

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(column_0_label)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "pk": "pk_%(table_name)s",
    }
)

markets = Table(
    "markets",
    metadata,
    Column("market_id", String, primary_key=True),
    Column("event_id", String, nullable=False),
    Column("condition_id", String, nullable=False),
    Column("slug", String, nullable=False, unique=True),
    Column("question", Text, nullable=False),
    Column("rule_hash", String(64), nullable=False),
    Column("status", String(32), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)
outcomes = Table(
    "outcomes",
    metadata,
    Column("token_id", String, primary_key=True),
    Column("market_id", ForeignKey("markets.market_id"), nullable=False),
    Column("label", Text, nullable=False),
    UniqueConstraint("market_id", "label"),
)
resolution_specs = Table(
    "resolution_specs",
    metadata,
    Column("market_id", ForeignKey("markets.market_id"), primary_key=True),
    Column("rules_hash", String(64), nullable=False),
    Column("original_rules", Text, nullable=False),
    Column("payload", JSON, nullable=False),
    Column("trade_allowed", Boolean, nullable=False),
)
rule_versions = Table(
    "rule_versions",
    metadata,
    Column("rules_hash", String(64), primary_key=True),
    Column("market_id", ForeignKey("markets.market_id"), primary_key=True),
    Column("original_rules", Text, nullable=False),
    Column("observed_at", DateTime(timezone=True), nullable=False),
)

# Phase-specific records share the same audit fields and are created through Alembic migrations.
for _name in (
    "weather_stations",
    "weather_provider_health",
    "orderbook_snapshots",
    "orderbook_deltas",
    "model_predictions",
    "signals",
    "orders",
    "fills",
    "positions",
    "resolutions",
    "risk_snapshots",
    "incidents",
    "backtest_runs",
    "model_versions",
):
    Table(
        _name,
        metadata,
        Column("id", String, primary_key=True),
        Column("recorded_at", DateTime(timezone=True), nullable=False),
        Column("payload", JSON, nullable=False),
    )
weather_observations = Table(
    "weather_observations",
    metadata,
    Column("id", String, primary_key=True),
    Column("station_id", String, nullable=False),
    Column("observed_at", DateTime(timezone=True), nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("temperature_celsius", Numeric(8, 3), nullable=False),
    Column("payload", JSON, nullable=False),
    UniqueConstraint("station_id", "observed_at", "received_at"),
)
Index(
    "ix_weather_observations_station_observed",
    weather_observations.c.station_id,
    weather_observations.c.observed_at,
)
