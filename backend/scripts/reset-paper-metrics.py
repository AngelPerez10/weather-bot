from __future__ import annotations

import argparse
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _load_checkpoint(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("Paper checkpoint root must be an object")
    for key in ("cash", "positions", "orders", "forecast_usage"):
        if key not in payload:
            raise ValueError(f"Paper checkpoint is missing {key!r}")
    if not isinstance(payload["positions"], list) or not isinstance(
        payload["orders"], list
    ):
        raise TypeError("Paper checkpoint positions and orders must be lists")
    return payload


def reset_metrics(path: Path, *, full: bool = False) -> tuple[Path, dict[str, int]]:
    resolved = path.resolve(strict=True)
    if not resolved.is_file():
        raise ValueError(f"Checkpoint is not a regular file: {resolved}")
    original_stat = resolved.stat()

    payload = _load_checkpoint(resolved)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = resolved.with_name(f"{resolved.name}.metrics-backup-{timestamp}")
    shutil.copy2(resolved, backup)
    os.chmod(backup, 0o600)

    previous = {
        "wins": int(payload.get("wins", 0)),
        "losses": int(payload.get("losses", 0)),
        "closed_trades": len(payload.get("closed_trades", [])),
        "open_positions": len(payload["positions"]),
        "orders_preserved": len(payload["orders"]),
    }
    # Financial state and all open-position evidence are intentionally kept.
    # Resetting cash or realized P&L while positions are open would create a
    # fictitious bankroll and change risk sizing. These fields only restart
    # evaluation counters and the learned shadow execution/calibration sample.
    if full:
        payload = {
            "cash": "300",
            "realized_pnl": "0",
            "metrics_realized_baseline": "0",
            "high_water_realized_profit": "0",
            "wins": 0,
            "losses": 0,
            "fills_today": 0,
            "account": {},
            "analytics": {},
            "forecast_usage": payload.get("forecast_usage"),
            "orders": [],
            "positions": [],
            "closed_trades": [],
            "metrics_reset_at": datetime.now(UTC).isoformat(),
        }
    else:
        payload.update(
            {
                "metrics_realized_baseline": str(payload.get("realized_pnl", "0")),
                "wins": 0,
                "losses": 0,
                "fills_today": 0,
                "closed_trades": [],
                "analytics": {},
                "metrics_reset_at": datetime.now(UTC).isoformat(),
            }
        )

    temporary = resolved.with_suffix(f"{resolved.suffix}.metrics-reset.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    os.chown(temporary, original_stat.st_uid, original_stat.st_gid)
    os.replace(temporary, resolved)
    return backup, previous


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reset paper evaluation metrics while preserving financial state."
    )
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument(
        "--full",
        action="store_true",
        help="Reset the paper bankroll and remove all positions/orders too.",
    )
    args = parser.parse_args()
    backup, previous = reset_metrics(args.checkpoint, full=args.full)
    print(f"backup={backup}")
    print(json.dumps(previous, sort_keys=True))


if __name__ == "__main__":
    main()
