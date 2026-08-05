from __future__ import annotations

"""Reset paper accounting while preserving the configured bank.

The command creates a timestamped copy beside the state file before clearing
positions, trades, signals and PnL. It leaves the desk paused so the operator
can inspect the fresh baseline before starting new paper entries.
"""

import argparse
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path


def reset(path: Path) -> Path:
    with path.open(encoding="utf-8") as handle:
        current = json.load(handle)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.stem}.pre-reset-{stamp}{path.suffix}")
    shutil.copy2(path, backup)

    bank = float(current.get("bank_usd", 1000.0))
    payload = {
        "bank_usd": bank,
        "status": "paused",
        "fee_bps": float(current.get("fee_bps", 0.0)),
        "fees_paid": 0.0,
        "realized_pnl": 0.0,
        "equity_high_water": bank,
        "positions": {},
        "closed_trips": [],
        "daily_realized": {},
        "daily_at": {},
        "curve": [],
        "last_ts": 0,
        "wins": 0,
        "losses": 0,
        "sells": 0,
    }
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    temp.replace(path)
    return backup


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=Path, required=True)
    args = parser.parse_args()
    print(reset(args.path))


if __name__ == "__main__":
    main()
