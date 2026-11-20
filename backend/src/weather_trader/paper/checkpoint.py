from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any


class PaperCheckpointStore:
    """Small atomic local fallback for the paper portfolio aggregate."""

    def __init__(self, path: str, *, backup_interval_seconds: int = 0) -> None:
        self._path = Path(path)
        self._backup_interval_seconds = backup_interval_seconds

    def has_backup(self) -> bool:
        return self._path.with_suffix(self._path.suffix + ".previous").is_file()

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
        with temporary.open("w", encoding="utf-8") as file:
            file.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o600)
        if self._backup_interval_seconds and self._path.is_file():
            backup = self._path.with_suffix(self._path.suffix + ".previous")
            if (
                not backup.exists()
                or time.time() - backup.stat().st_mtime >= self._backup_interval_seconds
            ):
                backup_temp = backup.with_suffix(backup.suffix + ".tmp")
                shutil.copyfile(self._path, backup_temp)
                os.chmod(backup_temp, 0o600)
                os.replace(backup_temp, backup)
        os.replace(temporary, self._path)

