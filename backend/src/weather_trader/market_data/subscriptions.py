"""Stable CLOB sharding and in-place subscription changes for public prices."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable

type Shard = tuple[str, ...]
type Send = Callable[[str], Awaitable[None]]


def plan_shards(
    targets: tuple[str, ...], previous: tuple[Shard, ...], capacity: int
) -> list[Shard]:
    """Keep each token on its socket. Empty slots retire only the matching socket."""
    if capacity < 1:
        raise ValueError("A subscription shard needs at least one slot")
    remaining = set(targets)
    shards: list[list[str]] = []
    for old in previous:
        retained = [token for token in old if token in remaining][:capacity]
        remaining.difference_update(retained)
        shards.append(retained)
    incoming = [token for token in dict.fromkeys(targets) if token in remaining]
    offset = 0
    for group in shards:
        count = min(capacity - len(group), len(incoming) - offset)
        group.extend(incoming[offset : offset + count])
        offset += count
    for index in range(offset, len(incoming), capacity):
        shards.append(incoming[index : index + capacity])
    return [tuple(group) for group in shards]


class SubscriptionChanges:
    """A single sender per socket. Mutations never await the network on the paper cycle."""

    def __init__(self) -> None:
        self.wakeup = asyncio.Event()
        self.desired: set[str] = set()
        self.repair: set[str] = set()
        self._removed: set[str] = set()
        self.waiting: set[str] = set()
        self._last_waiting: set[str] = set()
        self.snapshot_retries = 0
        self.added = 0
        self.removed = 0
        self.rebuilt = 0

    def change(self, tokens: Iterable[str]) -> None:
        wanted = set(tokens)
        if wanted == self.desired:
            return
        self._removed.update(self.desired - wanted)
        self.repair.intersection_update(wanted)
        self.repair.update(self._removed & wanted)
        self.waiting.intersection_update(wanted)
        self._last_waiting.intersection_update(wanted)
        self.waiting.update(wanted - self.desired)
        self.desired = wanted
        self.wakeup.set()

    def initial(self) -> set[str]:
        """Reset pending controls only when a brand new socket subscribes."""
        self.repair.clear()
        self._removed.clear()
        self.wakeup.clear()
        self.waiting = self.desired.copy()
        self._last_waiting.clear()
        return self.desired.copy()

    def received(self, token: str) -> None:
        self.waiting.discard(token)
        self._last_waiting.discard(token)

    def check_missing(self) -> None:
        """Retry only tokens still missing after a complete heartbeat interval."""
        overdue = (self.waiting & self._last_waiting) - self.repair
        if overdue:
            self.snapshot_retries += len(overdue)
            self.repair.update(overdue)
            self.wakeup.set()
        self._last_waiting = self.waiting.copy()

    def rebuild(self, token: str) -> None:
        if token in self.desired and token not in self.repair:
            self.waiting.add(token)
            self.repair.add(token)
            self.wakeup.set()

    async def reconcile(self, send: Send, active: set[str]) -> set[str]:
        self.wakeup.clear()
        wanted = self.desired.copy()
        repairs, self.repair = self.repair & active & wanted, set()
        self._removed.clear()
        removed = active - wanted
        added = wanted - active
        if removed or repairs:
            await send(
                json.dumps(
                    {
                        "assets_ids": sorted(removed | repairs),
                        "operation": "unsubscribe",
                    }
                )
            )
        if added or repairs:
            await send(
                json.dumps(
                    {
                        "assets_ids": sorted(added | repairs),
                        "operation": "subscribe",
                    }
                )
            )
        self.added += len(added)
        self.removed += len(removed)
        self.rebuilt += len(repairs)
        return wanted
