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

