from pathlib import Path


def test_backend_has_no_reference_wallet_or_activity_feed_dependency() -> None:
    source_root = Path(__file__).parents[1] / "src" / "weather_trader"
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in source_root.rglob("*.py")
    ).casefold()

    assert "0x6011655c4afb76f36dd1b08a137a1ba73466b31e" not in source
    assert "data-api.polymarket.com/activity" not in source
    assert "synthesis.trade" not in source
