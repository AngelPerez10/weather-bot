# Shadow Underround Monitor + Crypto Removal — Design Spec

**Date:** 2026-08-04  
**Status:** Approved  
**Repo:** Weather-bot (Certainty Snipe paper bot)

## 1. Goal

1. **Remove crypto completely** from the product surface: code, tests, config flags, universe category, docs that treat crypto as an active lane, and UI copy. No `crypto_enabled` stub left behind.
2. Add a **shadow-only** arbitrage monitor with two lanes that **do not** place paper fills and **do not** share entry/exit paths with the certainty sports snipe:
   - **Parity YES+NO** on binary markets
   - **Neg-risk / multi-outcome underround** on events with ≥3 complementary outcomes
3. Scan the **full active Polymarket discovery** universe (not only the sports watchlist).
4. Surface results on the existing desk UI under a new CRT-styled block.

## 2. Decisions locked

| Item | Choice |
|------|--------|
| Execution | **Shadow only** — detect + metrics, zero paper/live fills |
| Universe | **Full discovery** of active Polymarket markets/events |
| Hit rule | Strict: `sum_asks ≤ 1 − fees − 0.005` |
| Near miss | Separate band: `1 − fees − 0.005 < sum ≤ 1 − fees + 0.01` |
| Architecture | Dedicated `ArbMonitor` module in the existing worker |
| Certainty snipe | Unchanged entry/exit; arb never calls `PaperStore` fills |
| Crypto | **Deleted**, not disabled |

## 3. Non-goals

- Paper or live completion of underrounds
- Separate bank / deploy cap for arb (deferred until shadow proves edge)
- Push/Slack alerts
- Separate OS process or deploy unit
- Keeping crypto behind a flag “for later”
- Competing with the goal hot path for CPU priority

## 4. Crypto removal

Delete / purge:

- `backend/src/snipe_bot/crypto.py`
- `backend/tests/test_crypto.py`
- All `crypto_*` settings in `config.py` and env wiring
- `CryptoPriceFeed` construction and start/stop in `worker.py`
- Strategy branches: `_crypto_is_final`, `_crypto_should_warm`, external direction checks, skip reasons `crypto_*`
- Universe category `crypto_updown` and related classifiers in `universe.py`
- Compat/API config echoes of crypto knobs
- Frontend crypto Up/Down special-case copy where it implies an active lane
- Spec/plan docs that list crypto as an active day-1 universe — update to note removal

After removal, sports certainty snipe remains the only executable strategy.

## 5. Shadow arb lanes

### 5.1 Shared definitions

- Let `sum` = sum of best asks across the complementary outcome set.
- Let `fee_rate` = `arb_taker_fee_rate` (config; default **0.05**, same as `sports_taker_fee_rate`).
- Estimated fees: `fees_est = fee_rate * sum`.
- Edge: `edge = 1.0 - fees_est - sum`.
- Buffer: `arb_edge_buffer = 0.005`.
- Near-miss slack: `arb_near_miss_slack = 0.01`.

Classification per scan (mutually exclusive):

1. **Hit** if `edge ≥ arb_edge_buffer` **and** each leg has usable top-of-book depth for a shadow notional floor (default **$25** theoretical; if any leg lacks depth → **not a hit**).
2. Else **near_miss** if `-arb_near_miss_slack ≤ edge < arb_edge_buffer` (depth failure does **not** inflate near_miss by default).
3. Else ignore.

One market/event contributes **at most one** of {hit, near_miss} per scan.

### 5.2 Lane A — Parity YES+NO

- Applies to **binary** markets (exactly two tradeable outcomes).
- `sum = ask_yes + ask_no`.
- Missing either ask → ignore.

### 5.3 Lane B — Neg-risk / multi-outcome underround

- Applies when an event exposes **≥3** mutually exclusive outcomes.
- `sum = Σ best_ask_i` over that set.
- Incomplete ask set → ignore.

### 5.4 Isolation

- `ArbMonitor` never calls entry, sizing, or redeem helpers used by certainty snipe.
- No cash/deploy reservation.
- Runs only when bot `status == running` and `arb_monitor_enabled`.

## 6. Runtime cycle

- Own cadence: `arb_scan_every_sec` (default **2.5s**).
- Scheduled after (or at lower priority than) the certainty cycle / goal wake.
- Inputs: markets/events from discovery; asks via CLOB cache/WS or REST.
- Outputs: in-memory stats merged into `/api/state` as `arbitrage_monitor`.

## 7. API shape (`arbitrage_monitor`)

| Field | Meaning |
|-------|---------|
| `enabled` | monitor flag |
| `scans` | scan count since process start |
| `parity_hits` | strict YES+NO hits |
| `parity_near_miss` | YES+NO near misses |
| `neg_risk_hits` | multi-outcome hits |
| `neg_risk_near_miss` | multi-outcome near misses |
| `best_edge_seen` | max edge observed (hit-quality) |
| `best_last_scan` | best hit snapshot last scan, or null |
| `near_miss_last_scan` | best near_miss snapshot last scan, or null |
| `last_scan_ts` | unix seconds |
| `exhaustive_events_last_scan` | events classified this scan |
| `positive_events_last_scan` | hits this scan |
| `positive_event_scans` | scans that had ≥1 hit |

Snapshot: `{ kind: "parity" | "neg_risk", title, slug?, sum, fees_est, edge, outcomes: [{ name, ask }] }`

### Config keys

- `arb_monitor_enabled` (default true)
- `arb_taker_fee_rate` (default **0.05**)
- `arb_edge_buffer` (0.005)
- `arb_near_miss_slack` (0.01)
- `arb_shadow_notional_usd` (25)
- `arb_scan_every_sec` (2.5)

## 8. Panel

- New block under `PnlStrip`: **“Underround sombra”**.
- Signature: one edge strip + chips `YES+NO` / `MULTI`; four counters; meta line for best title.
- No trade CTAs.

## 9. Testing

- Unit tests: hit, near_miss, ignore, depth fail → not hit; binary vs ≥3.
- Config/universe tests updated after crypto purge.
- Strategy/sports tests remain green without crypto fixtures.

## 10. Done criteria

1. No executable crypto path remains.
2. Shadow monitor records hits/near_miss in unit tests.
3. `/api/state` exposes `arbitrage_monitor`.
4. Desk shows “Underround sombra”.
5. Certainty sports goal snipe entry/exit unchanged.
