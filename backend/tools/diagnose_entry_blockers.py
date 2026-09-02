"""Explain why the paper engine is not entering, using aggregates only.

Run on the VPS beside the service. Reads the local control API and, for the
candidates the engine reports as unbuyable, asks the public CLOB batch book
endpoint whether an ask genuinely exists. That answers the one question the
rejection counters cannot: is the engine too strict, or is there nothing to buy?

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
# The CLOB edge answers urllib's default agent string with 403 while serving the
# service's own HTTP client normally, so the probe would otherwise "prove" an
# empty book that is really just a blocked request.
USER_AGENT = "weather-trader-diagnostics/1.0"
HEADERS = {"Accept": "application/json", "User-Agent": USER_AGENT}


def fetch(url: str) -> object:
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def post_books(clob_base: str, token_ids: list[str]) -> list[dict[str, object]]:
    """Batch-fetch books the way the runtime's CLOB client does.

    The single-book GET route is not the path the service uses; /books is what
    it reconciles against, so it is also the honest ground truth to compare the
    engine's own view against.
    """

    body = json.dumps([{"token_id": token} for token in token_ids]).encode()
    request = urllib.request.Request(
        f"{clob_base}/books",
        data=body,
        headers={**HEADERS, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        payload = json.load(response)
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def decimal_or_none(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None


def best_ask_from_book(book: dict[str, object]) -> tuple[Decimal | None, Decimal]:
    """Return (best ask, depth at that ask) from a CLOB book payload."""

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
    parser.add_argument("--sample", type=int, default=40)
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
    # One market appears on both outcomes; dedupe so the sample spans distinct
    # books rather than re-checking the same one.
    seen: set[str] = set()
    tokens: list[str] = []
    for signal in unbuyable:
        token = str(signal.get("token_id") or "")
        if not token or token in seen:
            continue
        seen.add(token)
        tokens.append(token)
        if len(tokens) >= args.sample:
            break

    if not tokens:
        print("\nno unbuyable sealed candidates to probe")
        return 0

    print(f"\nprobing public CLOB books for {len(tokens)} sealed candidates...")
    try:
        books = post_books(args.clob, tokens)
    except urllib.error.HTTPError as exc:
        print(f"  probe failed: HTTP {exc.code}")
        print("\nINCONCLUSIVE: the probe never reached the CLOB, so this run")
        print("proves nothing about real liquidity.")
        return 0
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"  probe failed: {type(exc).__name__}")
        print("\nINCONCLUSIVE: the probe never reached the CLOB, so this run")
        print("proves nothing about real liquidity.")
        return 0

    real_ask = 0
    empty = 0
    ask_prices: list[Decimal] = []
    cheap_and_deep = 0
    returned: set[str] = set()
    for book in books:
        asset_id = str(book.get("asset_id") or "")
        if asset_id:
            returned.add(asset_id)
        ask, depth = best_ask_from_book(book)
        if ask is None:
            empty += 1
            continue
        real_ask += 1
        ask_prices.append(ask)
        if ask <= Decimal("0.985") and depth * ask >= Decimal(5):
            cheap_and_deep += 1
    missing = len([token for token in tokens if token not in returned])

    print(f"  books with a real ask  : {real_ask}")
    print(f"  books present, no ask  : {empty}")
    print(f"  tokens CLOB omitted    : {missing}")

    if ask_prices:
        ask_prices.sort()
        median = ask_prices[len(ask_prices) // 2]
        print(f"  real ask min/median/max: {ask_prices[0]} / {median} / {ask_prices[-1]}")
        print(f"  real asks <=0.985 with >=$5 depth: {cheap_and_deep}")
        print(
            "\nVERDICT: the engine reported no ask while the public book had one."
            " Investigate book subscription/coverage, not the entry gates."
        )
    else:
        print(
            "\nVERDICT: the public books are genuinely empty on the ask side."
            " Nothing to buy; the gates are not the binding constraint."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
