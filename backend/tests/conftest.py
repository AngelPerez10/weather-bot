import pytest

from weather_trader.config import Settings


@pytest.fixture(autouse=True)
def _settings_ignore_local_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests hermetic regardless of a real backend/.env on disk.

    Settings() defaults to reading ".env" from the current working directory,
    which is backend/ during a pytest run. A developer's local .env (needed to
    run the service outside the VPS) must never change what the test suite
    asserts.
    """

    monkeypatch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture(autouse=True)
def _forecast_lane_reversal_gate_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 2026-09-12 "extreme must have passed" gate blocks every forecast-only
    entry whose fixture does not stage a cooling reading held for 30 minutes,
    which is nearly every probabilistic-lane test written before it existed.
    Those tests exercise other gates, so the reversal gate is off for them and
    switched on explicitly by the tests that cover it. Production keeps the
    code default (on)."""

    monkeypatch.setenv("WEATHER_TRADER_PAPER_PROBABILISTIC_EXTREME_REVERSAL_ENABLED", "false")

