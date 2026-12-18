from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import cast

from fastapi import FastAPI, HTTPException
from prometheus_client import make_asgi_app

from weather_trader.api.diagnostics import PaperDiagnostics, paper_diagnostics
from weather_trader.api.store import ReadModel
from weather_trader.config import get_settings
from weather_trader.runtime import DiscoveryRuntime


def market_rows_for_date(
    read_model: ReadModel, target_date: date | None
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for market in read_model.markets.values():
        spec = read_model.specs.get(market.market_id)
        if target_date is not None and (spec is None or spec.local_date != target_date):
            continue
        payload = market.model_dump(mode="json")
        payload["resolution_spec"] = (
            spec.model_dump(mode="json") if spec is not None else None
        )
        rows.append(payload)
    return rows


def create_app() -> FastAPI:
    read_model = ReadModel()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = DiscoveryRuntime(get_settings(), read_model)
        app.state.runtime = runtime
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(
        title="Weather Trader Control API",
        version="0.1.0",
        docs_url="/docs",
        lifespan=lifespan,
    )
    app.state.read_model = read_model

    @app.get("/healthz")
    async def health() -> dict[str, object]:
        runtime_health = (
            app.state.runtime.health()
            if hasattr(app.state, "runtime")
            else {
                "status": "not_started",
                "last_success_at": None,
                "last_error": None,
            }
        )
        return {
            "status": runtime_health.get("status", "not_started"),
            "execution": get_settings().execution_mode.value,
            "discovery": runtime_health,
        }

    @app.get("/v1/markets")
    async def list_markets(local_date: date | None = None) -> list[dict[str, object]]:
        """Return markets with their parsed rules, optionally for one target day."""
        return market_rows_for_date(app.state.read_model, local_date)

    @app.get("/v1/markets/{market_id}/resolution-spec")
    async def resolution_spec(market_id: str) -> dict[str, object]:
        spec = app.state.read_model.specs.get(market_id)
        if spec is None:
            raise HTTPException(
                status_code=404, detail="Market has not been discovered"
            )
        return cast(dict[str, object], spec.model_dump(mode="json"))

    @app.get("/v1/shadow-proposals")
    async def shadow_proposals() -> list[dict[str, object]]:
        return [
            {
                "proposal_id": proposal.proposal_id,
                "market_id": proposal.market_id,
                "token_id": proposal.token_id,
                "generated_at": proposal.generated_at.isoformat(),
                "expires_at": proposal.expires_at.isoformat(),
                "limit_price": str(proposal.limit_price),
                "shares": str(proposal.shares),
                "expected_value": str(proposal.expected_value),
                "explanation": proposal.explanation,
                "status": proposal.status,
            }
            for proposal in app.state.read_model.shadow_proposals.values()
        ]

    @app.get("/v1/execution/readiness")
    async def execution_readiness() -> dict[str, object]:
        """Report dry-run validation and explicit blockers for real execution."""

        return cast(dict[str, object], app.state.runtime.execution_readiness())

    @app.get("/v1/paper/diagnostics")
    async def diagnostics() -> PaperDiagnostics:
        if not hasattr(app.state, "runtime"):
            raise HTTPException(status_code=503, detail="Paper engine is starting")
        return paper_diagnostics(app.state.runtime)

    @app.get("/v1/paper/account")
    async def paper_account() -> dict[str, object]:
        account = app.state.read_model.paper_account
        if account is None:
            raise HTTPException(
                status_code=503, detail="Paper/shadow engine is starting"
            )
        return cast(dict[str, object], account.model_dump(mode="json"))

    @app.get("/v1/paper/positions")
    async def paper_positions() -> list[dict[str, object]]:
        return [
            cast(dict[str, object], item.model_dump(mode="json"))
            for item in app.state.read_model.paper_positions
        ]

    @app.get("/v1/paper/orders")
    async def paper_orders() -> list[dict[str, object]]:
        return [
            cast(dict[str, object], item.model_dump(mode="json"))
            for item in app.state.read_model.paper_orders
        ]

    @app.get("/v1/paper/trades")
    async def paper_trades() -> list[dict[str, object]]:
        return [
            cast(dict[str, object], item.model_dump(mode="json"))
            for item in app.state.read_model.paper_trades
        ]

    @app.get("/v1/distribution")
    async def distribution() -> dict[str, object]:
        return cast(dict[str, object], app.state.runtime.distribution_snapshot())

    @app.get("/v1/mirror")
    async def mirror() -> dict[str, object]:
        return cast(dict[str, object], app.state.runtime.mirror_snapshot())

    @app.get("/v1/paper/signals")
    async def paper_signals() -> list[dict[str, object]]:
        return [
            cast(dict[str, object], item.model_dump(mode="json"))
            for item in app.state.read_model.paper_signals
        ]

    app.mount("/metrics", make_asgi_app())
    return app
