from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from .contracts import WeatherProvider


@dataclass(frozen=True)
class ProviderBinding:
    provider: WeatherProvider
    resolution_hosts: frozenset[str]


class WeatherProviderRegistry:
    """Routes only an exact resolution-source host to its designated provider."""

    def __init__(self, bindings: tuple[ProviderBinding, ...] = ()) -> None:
        self._bindings = bindings

    def primary_for_source(self, source_url: str | None) -> WeatherProvider | None:
        host = (urlparse(source_url or "").hostname or "").lower()
        for binding in self._bindings:
            if host in binding.resolution_hosts:
                return binding.provider
        return None
