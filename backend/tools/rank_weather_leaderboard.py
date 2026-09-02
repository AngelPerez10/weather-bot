"""Rank official Polymarket WEATHER leaderboard wallets by ref similarity."""

from __future__ import annotations

import json
import re
import urllib.request
from collections import Counter
from statistics import median

REF = "0x6011655c4afb76f36dd1b08a137a1ba73466b31e"
TEMP_RE = re.compile(r"(highest|lowest) temperature", re.I)
CITY_RE = re.compile(r"temperature in (.+?) be ", re.I)


def get_json(url: str) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": "weather-trader-research/1.0"})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def fingerprint(addr: str, limit: int = 150) -> dict | None:
    rows = get_json(f"https://data-api.polymarket.com/activity?user={addr}&limit={limit}")
    if not isinstance(rows, list) or not rows:
        return None
    buys = [r for r in rows if str(r.get("side", "")).upper() == "BUY"]
    temp = [r for r in rows if TEMP_RE.search(str(r.get("title") or ""))]
    no_buys = [r for r in buys if str(r.get("outcome", "")).lower() == "no"]
    sizes = [float(r.get("usdcSize") or 0) for r in buys if float(r.get("usdcSize") or 0) > 0]
    prices = [float(r.get("price") or 0) for r in buys if float(r.get("price") or 0) > 0]
    return {
        "temp_pct": round(100 * len(temp) / len(rows), 1),
        "buy_no_pct": round(100 * len(no_buys) / max(len(buys), 1), 1),
        "med_buy_usd": round(median(sizes), 2) if sizes else 0,
        "med_buy_price": round(median(prices), 3) if prices else 0,
        "high_price_buy_pct": round(
            100 * sum(1 for p in prices if p >= 0.9) / max(len(prices), 1), 1
        ),
        "cities": Counter(
            m.group(1).strip()
            for row in temp
            if (m := CITY_RE.search(str(row.get("title") or "")))
        ).most_common(4),
    }


def score(ref: dict, other: dict) -> float:
    s = 0.0
    s += min(ref["temp_pct"], other["temp_pct"]) * 0.35
    s += min(ref["buy_no_pct"], other["buy_no_pct"]) * 0.25
    if ref["med_buy_usd"] and other["med_buy_usd"]:
        s += min(ref["med_buy_usd"], other["med_buy_usd"]) / max(
            ref["med_buy_usd"], other["med_buy_usd"]
        ) * 20
    if other["med_buy_price"] >= 0.85:
        s += 15
    if other["high_price_buy_pct"] >= 50:
        s += 10
    ref_cities = {c for c, _ in ref["cities"]}
    other_cities = {c for c, _ in other["cities"]}
    s += len(ref_cities & other_cities) * 5
    return round(s, 1)


def main() -> None:
    ref_fp = fingerprint(REF)
    assert ref_fp is not None
    print("REF", json.dumps(ref_fp))

    board = get_json(
        "https://data-api.polymarket.com/v1/leaderboard"
        "?category=WEATHER&timePeriod=ALL&orderBy=PNL&limit=50"
    )
    if not isinstance(board, list):
        print("bad leaderboard")
        return

    ranked: list[tuple[float, dict]] = []
    for row in board:
        addr = str(row.get("proxyWallet") or "")
        if not addr or addr.lower() == REF.lower():
            continue
        fp = fingerprint(addr)
        if fp is None:
            continue
        ranked.append(
            (
                score(ref_fp, fp),
                {
                    "user": row.get("userName") or addr[:10],
                    "addr": addr,
                    "pnl": row.get("pnl"),
                    **fp,
                },
            )
        )
    ranked.sort(key=lambda item: item[0], reverse=True)

    print("\nTOP MATCHES (official WEATHER leaderboard, all-time PnL):")
    for sc, row in ranked[:12]:
        print(
            f"score={sc:4.1f}  {row['user']:22s}  pnl={float(row['pnl'] or 0):,.0f}  "
            f"temp={row['temp_pct']:5.1f}%  buy_no={row['buy_no_pct']:5.1f}%  "
            f"ticket=${row['med_buy_usd']:6.2f}  price={row['med_buy_price']:.3f}  "
            f"hi_price={row['high_price_buy_pct']:4.1f}%  cities={row['cities']}"
        )
        print(f"          {row['addr']}")


if __name__ == "__main__":
    main()
