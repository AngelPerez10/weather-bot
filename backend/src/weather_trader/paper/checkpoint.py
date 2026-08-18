from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any


class PaperCheckpointStore:
    """Small atomic local fallback for the paper portfolio aggregate."""

    def __init__(self, path: str) -> None:
        self._path = Path(path)

    async def load(self) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._load_sync)

    async def save(self, payload: dict[str, object]) -> None:
        await asyncio.to_thread(self._save_sync, payload)

    def _load_sync(self) -> dict[str, Any] | None:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise TypeError("Paper checkpoint root must be an object")
        return payload

    def _save_sync(self, payload: dict[str, object]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(f"{self._path.suffix}.tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.chmod(temporary, 0o600)
        os.replace(temporary, self._path)

