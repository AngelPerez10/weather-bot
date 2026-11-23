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
def _recent_history_veto_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 7-day history veto fails closed when a candidate has no history
    (2026-11-23), and most engine tests build candidates without any. Tests
    of the veto turn it on explicitly (an explicit Settings kwarg wins)."""

    monkeypatch.setenv("WEATHER_TRADER_PAPER_PROBABILISTIC_RECENT_HISTORY_DAYS", "0")
