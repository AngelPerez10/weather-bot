"""Compare Polymarket weather wallets to the reference and our bot fingerprint.

Research-only: never used for copytrading. Prints aggregate stats from the
public data-api activity feed.
"""

from __future__ import annotations

import json
import re
import urllib.request
from collections import Counter
from statistics import median

WALLETS: dict[str, str] = {
    "HighTempTation(ref)": "0x6011655c4afb76f36dd1b08a137a1ba73466b31e",
    "balthazar": "0x5a218c7ad04135830a45c41aaed7294df7809318",
    "gghff": "0x044f334595a7fd42c143e11c8ec47f23c8d1d1f1",
    "Hans323": "0x0f37cb80dee49d55b5f6d9e595d52591d6371410",
    "ColdMath": "0x594edb9112f526fa6a80b8f858a6379c8a2c1c11",
    "BeefSlayer": "0x331bf91c132af9d921e1908ca0979363fc47193f",
    "automatedAItradingbot": "0xd8f8c13644ea84d62e1ec88c5d1215e436eb0f11",
    "0xbbb7_top30d": "0xbbb7a11a00000000000000000000000000000000",
}

TEMP_RE = re.compile(r"(highest|lowest) temperature", re.I)
CITY_RE = re.compile(r"temperature in (.+?) be ", re.I)


def fetch(addr: str, limit: int = 200) -> list[dict]:
    url = f"https://data-api.polymarket.com/activity?user={addr}&limit={limit}"
    req = urllib.request.Request(url, headers={"User-Agent": "weather-trader-research/1.0"})
    with urllib.request.urlopen(req, timeout=30) as response:
        payload = json.load(response)
    return payload if isinstance(payload, list) else []


def analyze(name: str, addr: str) -> dict:
    rows = fetch(addr)
    if not rows:
        return {"name": name, "addr": addr, "error": "no rows"}

    buys = [r for r in rows if str(r.get("side", "")).upper() == "BUY"]
    temp = [r for r in rows if TEMP_RE.search(str(r.get("title") or ""))]
    no_buys = [r for r in buys if str(r.get("outcome", "")).lower() == "no"]
    sizes = [float(r.get("usdcSize") or 0) for r in buys if float(r.get("usdcSize") or 0) > 0]
    prices = [float(r.get("price") or 0) for r in buys if float(r.get("price") or 0) > 0]
    high_price_buys = [p for p in prices if p >= 0.9]

    cities: Counter[str] = Counter()
    for row in temp:
        match = CITY_RE.search(str(row.get("title") or ""))
        if match:
            cities[match.group(1).strip()] += 1

    return {
        "name": name,
        "addr": addr,
        "activity_rows": len(rows),
        "temp_pct": round(100 * len(temp) / len(rows), 1),
        "buy_no_pct": round(100 * len(no_buys) / max(len(buys), 1), 1),
        "med_buy_usd": round(median(sizes), 2) if sizes else 0,
        "med_buy_price": round(median(prices), 3) if prices else 0,
        "high_price_buy_pct": round(100 * len(high_price_buys) / max(len(prices), 1), 1),
        "top_cities": cities.most_common(6),
        "samples": [
            f"{row.get('side')} {row.get('outcome')} "
            f"${float(row.get('usdcSize') or 0):.2f} @{float(row.get('price') or 0):.3f} | "
            f"{str(row.get('title') or '')[:72]}"
            for row in temp[:3]
        ],
    }


def similarity_score(ref: dict, other: dict) -> float:
    """Higher = closer to ref fingerprint (not PnL)."""
    if "error" in other:
        return -1
    score = 0.0
    score += min(other["temp_pct"], ref["temp_pct"]) * 0.35
    score += min(other["buy_no_pct"], ref["buy_no_pct"]) * 0.25
  # ticket size: ref ~70-150
    ref_med = ref["med_buy_usd"] or 1
    other_med = other["med_buy_usd"] or 0
    if other_med:
        ratio = min(ref_med, other_med) / max(ref_med, other_med)
        score += ratio * 20
    # entry near 0.92-0.99
    if other["med_buy_price"] >= 0.85:
        score += 15
    if other["high_price_buy_pct"] >= 50:
        score += 10
    ref_cities = {c for c, _ in ref.get("top_cities", [])}
    other_cities = {c for c, _ in other.get("top_cities", [])}
    overlap = len(ref_cities & other_cities)
    score += overlap * 5
    return round(score, 1)


def main() -> None:
    results = []
    for name, addr in WALLETS.items():
        if "000000000000000000000000" in addr:
            continue
        try:
            results.append(analyze(name, addr))
        except Exception as exc:  # noqa: BLE001 - diagnostic script
            results.append({"name": name, "addr": addr, "error": str(exc)})

    ref = next(r for r in results if r["name"].startswith("HighTempTation"))
    print("=== REFERENCE FINGERPRINT ===")
    print(json.dumps(ref, ensure_ascii=False, indent=2))

    ranked = []
    for row in results:
        if row["name"].startswith("HighTempTation"):
            continue
        ranked.append((similarity_score(ref, row), row))
    ranked.sort(key=lambda item: item[0], reverse=True)

    print("\n=== SIMILARITY RANKING (behavioral, not PnL) ===")
    for score, row in ranked:
        print(f"\nscore={score}  {row['name']}")
        print(f"  {row.get('addr')}")
        if "error" in row:
            print(f"  ERROR: {row['error']}")
            continue
        print(
            f"  temp={row['temp_pct']}%  buy_no={row['buy_no_pct']}%  "
            f"med_ticket=${row['med_buy_usd']}  med_price={row['med_buy_price']}  "
            f"high_price_buys={row['high_price_buy_pct']}%"
        )
        print(f"  cities: {row['top_cities']}")
        for sample in row.get("samples", []):
            print(f"    - {sample}")


if __name__ == "__main__":
    main()
