"""Explain why the paper engine is not entering, using aggregates only.

Run on the VPS beside the service. Reads the local control API and, for the
candidates the engine reports as unbuyable, asks the public CLOB REST book
whether an ask genuinely exists. Answers the one question the rejection
counters cannot: is the engine too strict, or is there nothing to buy?

Prints only aggregate statistics -- never token IDs, credentials or secrets.

Usage:
    python3 diagnose_entry_blockers.py [--api URL] [--clob URL] [--sample N]
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from collections import Counter
from decimal import Decimal

TIMEOUT = 20.0


def fetch(url: str) -> object:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def decimal_or_none(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None


def best_ask_from_book(book: object) -> tuple[Decimal | None, Decimal]:
    """Return (best ask, depth at that ask) from a CLOB book payload."""

    if not isinstance(book, dict):
        return None, Decimal(0)
    levels = book.get("asks")
    if not isinstance(levels, list):
        return None, Decimal(0)
    best: Decimal | None = None
    depth = Decimal(0)
    for level in levels:
        if not isinstance(level, dict):
            continue
        price = decimal_or_none(level.get("price"))
        size = decimal_or_none(level.get("size")) or Decimal(0)
        if price is None or size <= 0:
            continue
        if best is None or price < best:
            best = price
            depth = size
    return best, depth


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8080")
    parser.add_argument("--clob", default="https://clob.polymarket.com")
    parser.add_argument("--sample", type=int, default=25)
    args = parser.parse_args()

    signals = fetch(f"{args.api}/v1/paper/signals")
    if not isinstance(signals, list):
        print("unexpected signals payload")
        return 1

    # A signal missing this reason is one the engine considers physically
    # sealed: the day's extreme already made the outcome irreversible.
    sealed = [
        signal
        for signal in signals
        if isinstance(signal, dict)
        and "monotonic_confirmation_required" not in (signal.get("reasons") or [])
    ]

    print(f"signals in window        : {len(signals)}")
    print(f"monotonically sealed     : {len(sealed)}")

    price_buckets: Counter[str] = Counter()
    for signal in sealed:
        ask = decimal_or_none(signal.get("ask_price"))
        if ask is None or ask >= 1:
            price_buckets["engine sees no ask (1.00)"] += 1
        elif ask > Decimal("0.985"):
            price_buckets["0.985-0.999 above entry cap"] += 1
        else:
            price_buckets["<=0.985 buyable"] += 1
    print("\nsealed candidates by engine-visible ask:")
    for label, count in price_buckets.most_common():
        print(f"  {count:5d}  {label}")

    unbuyable = [
        signal
        for signal in sealed
        if (decimal_or_none(signal.get("ask_price")) or Decimal(1)) >= 1
    ]
    # One market can appear on both outcomes; dedupe so the sample spans
    # distinct books rather than re-checking the same one.
    seen: set[str] = set()
    probes: list[dict[str, object]] = []
    for signal in unbuyable:
        token = str(signal.get("token_id") or "")
        if not token or token in seen:
            continue
        seen.add(token)
        probes.append(signal)
        if len(probes) >= args.sample:
            break

    if not probes:
        print("\nno unbuyable sealed candidates to probe")
        return 0

    print(f"\nprobing public CLOB books for {len(probes)} sealed candidates...")
    real_ask = 0
    empty = 0
    errors = 0
    error_kinds: Counter[str] = Counter()
    ask_prices: list[Decimal] = []
    cheap_and_deep = 0
    for signal in probes:
        token = str(signal.get("token_id"))
        try:
            book = fetch(f"{args.clob}/book?token_id={token}")
        except urllib.error.HTTPError as exc:
            errors += 1
            error_kinds[f"HTTP {exc.code}"] += 1
            continue
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            errors += 1
            error_kinds[type(exc).__name__] += 1
            continue
        ask, depth = best_ask_from_book(book)
        if ask is None:
            empty += 1
            continue
        real_ask += 1
        ask_prices.append(ask)
        if ask <= Decimal("0.985") and depth * ask >= Decimal(5):
            cheap_and_deep += 1

    print(f"  books with a real ask  : {real_ask}")
    print(f"  genuinely empty books  : {empty}")
    print(f"  fetch errors           : {errors}")
    for kind, count in error_kinds.most_common():
        print(f"      {count:5d}  {kind}")
    if errors == len(probes):
        print(
            "\nINCONCLUSIVE: every probe failed, so this run proves nothing"
            " about real liquidity. Fix the probe path before concluding."
        )
        return 0
    if ask_prices:
        ask_prices.sort()
        median = ask_prices[len(ask_prices) // 2]
        print(f"  real ask min/median/max: {ask_prices[0]} / {median} / {ask_prices[-1]}")
        print(f"  real asks <=0.985 with >=$5 depth: {cheap_and_deep}")
        if real_ask:
            print(
                "\nVERDICT: the engine reported no ask while the public book had"
                " one -- investigate book subscription/coverage, not the gates."
            )
    else:
        print(
            "\nVERDICT: the public books are genuinely empty on the ask side."
            " Nothing to buy; the gates are not the binding constraint."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
