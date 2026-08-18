# Alembic migrations

Use Alembic revisions to materialize `weather_trader.database.metadata` in PostgreSQL.
Do not use `create_all` in production: every schema change needs a reviewed, reversible
migration. The initial deployment must also enable TimescaleDB before converting the
time-series tables after retention and ingestion volumes are approved.
