"""Running without the PostgreSQL audit mirror (local machine, no database).

The local checkpoint is the source of truth for paper state, so an operator may
switch the audit mirror off. Then nothing may try to reach PostgreSQL: a missing
database must not surface as a degraded service.
"""

from __future__ import annotations

from weather_trader.api.store import ReadModel
from weather_trader.config import Settings
from weather_trader.database import (
    DisabledDiscoveryRepository,
    DisabledPaperRepository,
    DiscoveryRepository,
    PaperRepository,
)
from weather_trader.runtime import DiscoveryRuntime


def test_database_mirror_is_enabled_by_default() -> None:
    runtime = DiscoveryRuntime(Settings(), ReadModel())
    assert isinstance(runtime._repository, DiscoveryRepository)
    assert isinstance(runtime._paper_repository, PaperRepository)


def test_disabled_database_uses_repositories_that_never_connect() -> None:
    runtime = DiscoveryRuntime(Settings(database_enabled=False), ReadModel())
    assert isinstance(runtime._repository, DisabledDiscoveryRepository)
    assert isinstance(runtime._paper_repository, DisabledPaperRepository)


async def test_disabled_repositories_are_successful_no_ops() -> None:
    discovery = DisabledDiscoveryRepository()
    paper = DisabledPaperRepository()
    await discovery.upsert([])
    assert await paper.load() is None
    await paper.save(state={"cash": "300"}, signals=[], orders=[], positions=[], fills=[])
    assert not hasattr(paper, "prune_paper_history")
    assert not hasattr(paper, "prune_signal_events")
