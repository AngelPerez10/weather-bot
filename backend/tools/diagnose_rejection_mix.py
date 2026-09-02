"""Break the paper signal window down by rejection reason and lane.

Answers "is the bot too strict, or is there nothing to trade?" one level
deeper than diagnose_entry_blockers.py: that tool only separates sealed from
unsealed candidates, so a gate that fires *after* the monotonic check is
invisible to it. This ranks every reason the engine recorded, then shows the
reason mix for the sealed subset alone -- the population that could actually
have become an entry.

Prints aggregates only: never token IDs, credentials or secrets.

Usage (on the VPS):
    python3 diagnose_rejection_mix.py [--api URL]
"""

from __future__ import annotations

import argparse
import json
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

TIMEOUT = 20.0
HEADERS = {"Accept": "application/json", "User-Agent": "weather-trader-diagnostics/1.0"}


def fetch(url: str) -> object:
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def decimal_or_none(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None


def parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8080")
    args = parser.parse_args()

    signals = fetch(f"{args.api}/v1/paper/signals")
    if not isinstance(signals, list):
        print("unexpected signals payload")
        return 1
    rows = [item for item in signals if isinstance(item, dict)]

    now = datetime.now(UTC)
    stamps = [ts for ts in (parse_ts(row.get("created_at")) for row in rows) if ts]
    if stamps:
        print(
            f"signal window: {len(rows)} rows, "
            f"oldest {(now - min(stamps)).total_seconds() / 60:.0f} min ago, "
            f"newest {(now - max(stamps)).total_seconds() / 60:.1f} min ago"
        )
    else:
        print(f"signal window: {len(rows)} rows (no timestamps)")

    approved = [row for row in rows if not (row.get("reasons") or [])]
    print(f"approved (no rejection reasons): {len(approved)}")

    all_reasons: Counter[str] = Counter()
    for row in rows:
        for reason in row.get("reasons") or []:
            all_reasons[str(reason)] += 1
    print("\n=== every rejection reason, all signals ===")
    for reason, count in all_reasons.most_common(30):
        print(f"  {count:5d}  {reason}")

    sealed = [
        row
        for row in rows
        if "monotonic_confirmation_required" not in (row.get("reasons") or [])
    ]
    print(f"\n=== sealed subset: {len(sealed)} signals ===")
    sealed_reasons: Counter[str] = Counter()
    for row in sealed:
        for reason in row.get("reasons") or []:
            sealed_reasons[str(reason)] += 1
    if not sealed_reasons:
        print("  (no rejection reasons on sealed candidates)")
    for reason, count in sealed_reasons.most_common(30):
        print(f"  {count:5d}  {reason}")

    # A sealed candidate priced above the entry cap is a different problem from
    # one with no book at all: the first means the market already agrees and the
    # fee round-trip no longer clears, the second means there is nothing to buy.
    print("\n=== sealed candidates by engine-visible ask ===")
    buckets: Counter[str] = Counter()
    for row in sealed:
        ask = decimal_or_none(row.get("ask_price"))
        if ask is None or ask >= 1:
            buckets["no ask visible (1.00)"] += 1
        elif ask > Decimal("0.985"):
            buckets["0.986-0.999 above PAPER_MAX_ENTRY_PRICE"] += 1
        elif ask >= Decimal("0.97"):
            buckets["0.970-0.985 fast lane, buyable"] += 1
        else:
            buckets["<0.970 value lane, buyable"] += 1
    for label, count in buckets.most_common():
        print(f"  {count:5d}  {label}")

    print("\n=== first-mover tier mix, all signals ===")
    tiers: Counter[str] = Counter(str(row.get("first_mover_tier") or "none") for row in rows)
    for tier, count in tiers.most_common():
        print(f"  {count:5d}  {tier}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
