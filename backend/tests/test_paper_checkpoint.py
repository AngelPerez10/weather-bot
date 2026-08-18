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
