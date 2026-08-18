"""Create the auditable weather trader schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-08-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT_TABLES = (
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
)


def upgrade() -> None:
    op.create_table(
        "markets",
        sa.Column("market_id", sa.String(), nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("condition_id", sa.String(), nullable=False),
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("rule_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("market_id", name=op.f("pk_markets")),
        sa.UniqueConstraint("slug", name=op.f("uq_markets_slug")),
    )
    op.create_table(
        "rule_versions",
        sa.Column("rules_hash", sa.String(length=64), nullable=False),
        sa.Column("market_id", sa.String(), nullable=False),
        sa.Column("original_rules", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["market_id"],
            ["markets.market_id"],
            name=op.f("fk_rule_versions_market_id_markets"),
        ),
        sa.PrimaryKeyConstraint(
            "rules_hash", "market_id", name=op.f("pk_rule_versions")
        ),
    )
    op.create_table(
        "outcomes",
        sa.Column("token_id", sa.String(), nullable=False),
        sa.Column("market_id", sa.String(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["market_id"],
            ["markets.market_id"],
            name=op.f("fk_outcomes_market_id_markets"),
        ),
        sa.PrimaryKeyConstraint("token_id", name=op.f("pk_outcomes")),
        sa.UniqueConstraint("market_id", "label", name=op.f("uq_outcomes_market_id")),
    )
    op.create_table(
        "resolution_specs",
        sa.Column("market_id", sa.String(), nullable=False),
        sa.Column("rules_hash", sa.String(length=64), nullable=False),
        sa.Column("original_rules", sa.Text(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("trade_allowed", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["market_id"],
            ["markets.market_id"],
            name=op.f("fk_resolution_specs_market_id_markets"),
        ),
        sa.PrimaryKeyConstraint("market_id", name=op.f("pk_resolution_specs")),
    )
    for table_name in AUDIT_TABLES:
        op.create_table(
            table_name,
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table_name}")),
        )
    op.create_table(
        "weather_observations",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("station_id", sa.String(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("temperature_celsius", sa.Numeric(8, 3), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_weather_observations")),
        sa.UniqueConstraint(
            "station_id",
            "observed_at",
            "received_at",
            name=op.f("uq_weather_observations_station_id"),
        ),
    )
    op.create_index(
        "ix_weather_observations_station_observed",
        "weather_observations",
        ["station_id", "observed_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_weather_observations_station_observed",
        table_name="weather_observations",
    )
    op.drop_table("weather_observations")
    for table_name in reversed(AUDIT_TABLES):
        op.drop_table(table_name)
    op.drop_table("resolution_specs")
    op.drop_table("outcomes")
    op.drop_table("rule_versions")
    op.drop_table("markets")
