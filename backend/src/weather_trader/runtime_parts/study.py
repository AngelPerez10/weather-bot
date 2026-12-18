"""Timers and persistence for the read-only confirmation experiment."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx

from weather_trader.analysis.confirmation_store import Trial
from weather_trader.analysis.race_log import Crossing
from weather_trader.market_data import LocalOrderBook
from weather_trader.paper import PaperCandidate
from weather_trader.runtime_parts.candidates import CandidatesLayer

logger = logging.getLogger("weather_trader.runtime")


class StudyLayer(CandidatesLayer):
    def _study_candidate(self, token: str, book: LocalOrderBook | None) -> PaperCandidate | None:
        contract = self._contracts().for_token(token)
        if contract is None or book is None or token not in self._book_metadata:
            return None
        evidence = self._station_evidence(contract)
        if evidence is None:
            return None
        return evidence.candidate(contract, "No" if contract.no_token == token else "Yes", book)

    def _begin_study(self, crossing: Crossing, book: LocalOrderBook | None) -> None:
        if self._study is None:
            return
        spec = self._read_model.specs.get(crossing.market.market_id)
        if spec is not None:
            self._study.start(
                crossing, spec.rules_hash, self._study_candidate(crossing.token, book)
            )

    def _latest_study_candidate(self, trial: Trial) -> PaperCandidate | None:
        return self._study_candidate(trial.token_id, self._raw_book(trial.token_id))

    async def _run_study_clock(self) -> None:
        study = self._study
        if study is None or not study.ready:
            return
        while True:
            study.wakeup.clear()
            study.advance(datetime.now(UTC), self._latest_study_candidate)
            timeout = study.next_timeout(datetime.now(UTC))
            try:
                await asyncio.wait_for(study.wakeup.wait(), timeout)
            except TimeoutError:
                pass

    async def _save_measurements(self) -> None:
        if self._race_log is not None:
            await self._race_log.flush()
        if self._study is not None:
            await self._study.flush()

    async def _run_measurement_writes(self) -> None:
        while True:
            await asyncio.sleep(1)
            await self._save_measurements()

    async def _run_study_settlement(self) -> None:
        study = self._study
        if study is None or not study.ready:
            return
        while True:
            try:
                await self._reconcile_study()
                study.prune_memory(datetime.now(UTC))
            except Exception as exc:  # noqa: BLE001 - isolate the independent polling task
                study.resolution_error = type(exc).__name__
                logger.warning(
                    "Confirmation study resolution unavailable: %s", study.resolution_error
                )
            await asyncio.sleep(max(60, self._settings.paper_market_resolution_refresh_seconds))

    async def _reconcile_study(self) -> None:
        study = self._study
        if study is None:
            return
        # The experiment never passes a market to portfolio reconciliation.
        # Prefer disappeared markets, which may have just resolved.
        unresolved = sorted(
            study.unresolved(), key=lambda mid: (mid in self._read_model.markets, mid)
        )
        failed = None
        for market_id in unresolved:
            try:
                result = await self._client.get_market_resolution(market_id)
                if result.market_id == market_id:
                    study.settle(result)
            except (httpx.HTTPError, TypeError, ValueError, ArithmeticError) as exc:
                failed = type(exc).__name__
        study.resolution_error = failed
