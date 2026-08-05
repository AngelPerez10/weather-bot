from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def extract_polymarket_slug(value: str) -> str | None:
    """Extract an event slug from a Polymarket URL or a bare slug."""

    raw = value.strip()
    if not raw:
        return None
    if "://" not in raw and " " in raw:
        return None
    parsed = urlparse(raw if "://" in raw else f"https://polymarket.com/event/{raw}")
    parts = [part for part in parsed.path.split("/") if part]
    if "event" in parts:
        index = parts.index("event")
        return parts[index + 1] if index + 1 < len(parts) else None
    if "market" in parts:
        index = parts.index("market")
        return parts[index + 1] if index + 1 < len(parts) else None
    # Localized sports links use /es/sports/{league}/{event-slug} rather than
    # /event/{slug}.  The final path component is still the Gamma event slug.
    if "sports" in parts and len(parts) > parts.index("sports") + 1:
        return parts[-1]
    if " " not in raw and len(raw) <= 180:
        return raw.split("#", 1)[0].split("?", 1)[0].strip("/") or None
    return None


class SportsWatchlist:
    """Small persistent operator watchlist, separate from paper accounting."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        items = payload.get("items") if isinstance(payload, dict) else payload
        if isinstance(items, list):
            self._items = []
            for item in items:
                if not isinstance(item, dict) or not item.get("query"):
                    continue
                normalized = dict(item)
                normalized["slug"] = extract_polymarket_slug(str(normalized["query"])) or normalized.get("slug")
                self._items.append(normalized)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp-{uuid.uuid4().hex}")
        temporary.write_text(json.dumps({"items": self._items}, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def items(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for item in self._items:
            normalized = dict(item)
            normalized["slug"] = extract_polymarket_slug(str(normalized.get("query") or "")) or normalized.get("slug")
            result.append(normalized)
        return result

    def find_duplicate(self, query: str) -> dict[str, Any] | None:
        value = " ".join(query.strip().split())
        if not value:
            return None
        normalized = value.casefold()
        slug = (extract_polymarket_slug(value) or "").casefold() or None
        for item in self._items:
            existing_query = str(item.get("query") or "").casefold()
            if existing_query == normalized:
                return dict(item)
            existing_slug = (
                extract_polymarket_slug(str(item.get("query") or ""))
                or item.get("slug")
                or ""
            )
            existing_slug = str(existing_slug).casefold() or None
            if slug and existing_slug and slug == existing_slug:
                return dict(item)
        return None

    def add(self, query: str) -> dict[str, Any]:
        value = " ".join(query.strip().split())
        if not value or len(value) > 240:
            raise ValueError("El partido o slug debe tener entre 1 y 240 caracteres")
        duplicate = self.find_duplicate(value)
        if duplicate is not None:
            raise ValueError("Ese partido ya está en la lista de vigilancia")
        item = {
            "id": uuid.uuid4().hex[:12],
            "query": value,
            "slug": extract_polymarket_slug(value),
            "added_ts": int(time.time()),
        }
        self._items.append(item)
        self._save()
        return dict(item)

    def remove(self, item_id: str) -> bool:
        before = len(self._items)
        self._items = [item for item in self._items if str(item.get("id")) != item_id]
        if len(self._items) == before:
            return False
        self._save()
        return True
