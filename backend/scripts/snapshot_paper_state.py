from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.request import urlopen


def _get_json(base_url: str, path: str) -> Any:
    with urlopen(f"{base_url.rstrip('/')}{path}", timeout=10) as response:
        return json.load(response)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Atomically snapshot the in-memory paper portfolio"
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument(
        "--output", default="/var/lib/weather-trader/paper-state.json"
    )
    args = parser.parse_args()

    account = _get_json(args.base_url, "/v1/paper/account")
    orders = _get_json(args.base_url, "/v1/paper/orders")
    positions = _get_json(args.base_url, "/v1/paper/positions")
    trades = _get_json(args.base_url, "/v1/paper/trades")
    payload = {
        "checkpointed_at": datetime.now(UTC).isoformat(),
        "cash": account["cash"],
        "realized_pnl": account["realized_pnl"],
        "high_water_realized_profit": account["high_water_realized_profit"],
        "wins": account["wins"],
        "losses": account["losses"],
        "fills_today": account["fills_today"],
        "account": account,
        "orders": orders,
        "positions": positions,
        "closed_trades": trades,
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(f"{output.suffix}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, output)
    print(
        json.dumps(
            {
                "output": str(output),
                "orders": len(orders),
                "positions": len(positions),
                "closed_trades": len(trades),
                "cash": account["cash"],
            }
        )
    )


if __name__ == "__main__":
    main()
