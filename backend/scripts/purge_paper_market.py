from __future__ import annotations

import argparse
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


FLAT_PNL_EPS_USD = 0.005
try:
    PNL_TZ = ZoneInfo("America/Mexico_City")
except Exception:  # pragma: no cover - Windows without tzdata
    PNL_TZ = timezone(timedelta(hours=-6))


def _matches(row: dict[str, Any], needle: str) -> bool:
    return needle.casefold() in str(row.get("title") or "").casefold()


def _position_cost(row: dict[str, Any]) -> float:
    return float(row.get("cost_basis_usd") or 0.0)


def _rebuild_realized(payload: dict[str, Any]) -> None:
    trips = sorted(
        payload.get("closed_trips") or [],
        key=lambda trip: (int(trip.get("closed_ts") or 0), str(trip.get("market_id") or "")),
    )
    realized = 0.0
    wins = 0
    losses = 0
    daily: dict[str, float] = {}
    daily_at: dict[str, int] = {}
    curve: list[dict[str, Any]] = []
    for trip in trips:
        pnl = float(trip.get("pnl") or 0.0)
        closed_ts = int(trip.get("closed_ts") or 0)
        realized += pnl
        if pnl >= FLAT_PNL_EPS_USD:
            result = "win"
            wins += 1
        elif pnl <= -FLAT_PNL_EPS_USD:
            result = "loss"
            losses += 1
        else:
            result = "flat"
        trip["result"] = result
        day = datetime.fromtimestamp(closed_ts, tz=PNL_TZ).strftime("%Y-%m-%d")
        daily[day] = daily.get(day, 0.0) + pnl
        daily_at[day] = max(daily_at.get(day, 0), closed_ts)
        curve.append(
            {
                "ts": closed_ts,
                "pnl": pnl,
                "cumulative": realized,
                "day": day,
                "outcome": trip.get("outcome"),
                "market_id": trip.get("market_id"),
            }
        )

    payload["closed_trips"] = trips
    payload["realized_pnl"] = realized
    payload["wins"] = wins
    payload["losses"] = losses
    payload["sells"] = len(trips)
    payload["daily_realized"] = daily
    payload["daily_at"] = daily_at
    payload["curve"] = curve
    payload["equity_high_water"] = max(
        float(payload.get("bank_usd") or 0.0),
        max((float(payload.get("bank_usd") or 0.0) + float(point["cumulative"]) for point in curve), default=0.0),
    )


def purge(path: Path, contains: str, *, apply: bool) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)

    positions = payload.get("positions") if isinstance(payload.get("positions"), dict) else {}
    trips = payload.get("closed_trips") if isinstance(payload.get("closed_trips"), list) else []
    matched_position_keys = [
        key for key, row in positions.items() if isinstance(row, dict) and _matches(row, contains)
    ]
    matched_trips = [row for row in trips if isinstance(row, dict) and _matches(row, contains)]
    removed_cost = sum(_position_cost(positions[key]) for key in matched_position_keys)
    removed_pnl = sum(float(row.get("pnl") or 0.0) for row in matched_trips)

    result: dict[str, Any] = {
        "applied": apply,
        "contains": contains,
        "positions_before": len(positions),
        "positions_removed": len(matched_position_keys),
        "open_cost_removed_usd": round(removed_cost, 8),
        "closed_before": len(trips),
        "closed_removed": len(matched_trips),
        "closed_pnl_removed_usd": round(removed_pnl, 8),
    }
    if not apply:
        return result
    if not matched_position_keys and not matched_trips:
        raise SystemExit(f"No paper rows matched {contains!r}; state was not changed")

    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup = path.with_name(f"{path.stem}.pre-purge-{stamp}{path.suffix}")
    shutil.copy2(path, backup)

    for key in matched_position_keys:
        positions.pop(key, None)
    payload["positions"] = positions
    if matched_trips:
        payload["closed_trips"] = [row for row in trips if not _matches(row, contains)]
        _rebuild_realized(payload)

    remaining_fees = sum(
        float(row.get("fees_usd") or 0.0)
        for row in positions.values()
        if isinstance(row, dict)
    ) + sum(
        float(row.get("fees_usd") or 0.0)
        for row in payload.get("closed_trips") or []
        if isinstance(row, dict)
    )
    payload["fees_paid"] = remaining_fees

    timestamps = [
        int(row.get("opened_ts") or 0)
        for row in positions.values()
        if isinstance(row, dict)
    ] + [
        int(row.get("closed_ts") or 0)
        for row in payload.get("closed_trips") or []
        if isinstance(row, dict)
    ]
    payload["last_ts"] = max(timestamps, default=0)

    temporary = path.with_suffix(path.suffix + ".purge-tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)

    result.update(
        {
            "backup": str(backup),
            "positions_after": len(positions),
            "closed_after": len(payload.get("closed_trips") or []),
            "realized_pnl_after": float(payload.get("realized_pnl") or 0.0),
        }
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Remove one paper market family without resetting the session")
    parser.add_argument("--path", type=Path, required=True)
    parser.add_argument("--contains", required=True, help="Case-insensitive title fragment")
    parser.add_argument("--apply", action="store_true", help="Write the change; otherwise only report matches")
    args = parser.parse_args()
    print(json.dumps(purge(args.path, args.contains, apply=args.apply), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
