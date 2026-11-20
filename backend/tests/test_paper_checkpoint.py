import json

from weather_trader.paper import PaperCheckpointStore


async def test_checkpoint_round_trip_is_atomic(tmp_path) -> None:
    path = tmp_path / "paper-state.json"
    store = PaperCheckpointStore(str(path))
    payload = {"cash": "301.25", "positions": [{"position_id": "p1"}]}

    await store.save(payload)

    assert await store.load() == payload
    assert json.loads(path.read_text(encoding="utf-8")) == payload
    assert not path.with_suffix(".json.tmp").exists()


async def test_checkpoint_keeps_a_previous_snapshot(tmp_path) -> None:
    path = tmp_path / "paper-state.json"
    store = PaperCheckpointStore(str(path), backup_interval_seconds=300)
    await store.save({"cash": "300"})
    await store.save({"cash": "299"})
    await store.save({"cash": "298"})
    assert await store.load() == {"cash": "298"}
    assert store.has_backup()
    assert json.loads(path.with_suffix(".json.previous").read_text()) == {"cash": "300"}
