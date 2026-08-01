# Certainty Snipe Bot (Paper) — Design Spec

**Date:** 2026-07-31  
**Status:** Draft for user review  
**Repo:** Weather-bot (backend rebuild; keep existing React dashboard)

## 1. Goal

Replace the deleted weather strategy with a **minimal paper bot** that follows the observable BA26 pattern:

- Buy outcomes that already trade as near-certain (**ask ≥ 0.98**)
- Hold until market resolution (no book sells in v1)
- Realize PnL via simulated **redeem** at $0 or $1
- Expose the **same `/api/*` contract** the current dashboard already polls

Reference wallet (strategy inspiration, not live copy-trading):  
`0xba264376d6fef08f23a44db4153d12d47f5f23c9`

## 2. Decisions locked

| Item | Choice |
|------|--------|
| Interface | Reuse existing dashboard (compatible API) |
| Mode | Paper only in v1 |
| Bank | **$1,000** |
| Size | **$25** fixed per entry |
| Min ask | **≥ 0.98** |
| Universe | Crypto **Up/Down** + **late sports** from day 1 |
| Architecture | FastAPI + background poll worker + JSON state file |
| Port | `8787` locally; bind `0.0.0.0:$PORT` for deploy |

## 3. Non-goals (v1)

- Live / real-money trading
- Literal copy of BA26 fills
- Maker quotes, queue simulation, rebates
- CLOB WebSocket (REST poll is enough)
- Weather / temperature markets
- Full markout / forward-test / readiness machinery (return safe defaults so the UI does not crash)

## 4. Strategy rules

### 4.1 Universe filters

A market is eligible when **all** hold:

1. **Category**
   - **Crypto Up/Down:** title/slug contains “up or down” (and typically BTC/ETH/Sol window markets), binary Up/Down outcomes; **or**
   - **Sports late:** sports-related event/slug (NBA, NFL, soccer, player props, moneylines, spreads, O/U, etc.) where the chosen outcome’s **best ask ≥ 0.98**
2. Market is **active / not fully resolved** when scanned
3. Token ask **≥ `min_ask` (0.98)**
4. Book depth at that ask supports at least the shares needed for a **$25** notional (or we size down to available depth, minimum **$5**; skip if below)

### 4.2 Entry

- Side: **BUY** only
- Notional: **$25** (or depth-capped ≥ $5)
- Shares ≈ `notional / ask`
- Paper fill: immediate at **ask** (taker assumption)
- Paper fee: configurable; default **0** in v1 (document hook for later)
- At most **one open position** per `(condition_id, outcome)`
- Skip if `deployed_usd + notional > max_deploy_usd` (**$400** default = 16 × $25)
- Skip if cash available < notional

### 4.3 Exit

- No SELL orders in v1
- When Gamma/CLOB reports the market resolved (or closed with payout vector):
  - Winning outcome redeems at **$1 / share**
  - Losing outcome redeems at **$0**
  - Record closed trip with `result` win/loss and `pnl`
- Unrealized mark while open: `mark = last_ask_or_mid` (fallback entry price if book missing)

### 4.4 Cycle

- Loop every **3 seconds** while `status == running`
- Each cycle: discover/refresh candidates → score/filter → enter → settle resolved → emit `last_cycle` pulse
- `pause` stops new entries and settlements still run (or pause both — **settlements always run** so paper accounting stays honest)

## 5. System shape

```
┌─────────────┐   poll /api/*    ┌──────────────────┐
│  Vite React │ ◄─────────────── │  FastAPI :8787   │
│  dashboard  │                  │  + worker task    │
└─────────────┘                  └────────┬─────────┘
                                          │
                     Gamma + CLOB REST ───┤
                                          ▼
                                   state.json (paper)
```

### 5.1 Backend modules (new `backend/`)

| Module | Responsibility |
|--------|----------------|
| `config.py` | Env: bank, size, min_ask, max_deploy, poll_sec, fees |
| `store.py` | Persist positions, fills, settlements, events, equity |
| `polymarket.py` | Gamma search + CLOB book/price helpers |
| `strategy.py` | Filters, entry, redeem logic |
| `worker.py` | Async loop start/pause |
| `api.py` | Routes matching dashboard |
| `compat_state.py` | Build full `BotState`-shaped JSON with zeros for unused blocks |
| `main.py` / CLI | `uvicorn` entry |

Package name can stay `wx_bot` for less frontend churn, or rename to `snipe_bot` and keep API paths identical. **Prefer `snipe_bot` package name** with API unchanged; update README.

### 5.2 Persistence

Single JSON file (e.g. `backend/data/paper_state.json`):

- `bank_usd`, `status`, high-water, fees
- positions: market_id, token_id, outcome, shares, avg_price, fills[], opened_ts, status
- closed_trips[] (for `/api/trades`)
- events[] (ring buffer)
- daily_realized map + curve steps for `/api/pnl/history`

Ephemeral filesystem note: on Render free tier, disk resets; for VPS use a persistent path. Document `SNIPE_STATE_PATH`.

## 6. API contract (dashboard compatibility)

Must implement at least what `frontend/src/lib/api.ts` calls on the hot path:

| Endpoint | Behavior |
|----------|----------|
| `GET /api/health` | `{ ok: true }` |
| `GET /api/state` | Full BotState-shaped object; unused metrics = empty/zero |
| `GET /api/positions` | Open + closed rows with title/city/day/outcome/pnl fields the UI expects; `city` may be `"—"` for non-weather |
| `GET /api/signals?limit=` | Recent candidate evaluations (qualified = entered or would-enter) |
| `GET /api/trades` | Closed trips newest first (`result`, `pnl`, `entry_avg`, `exit_price`, timestamps) |
| `GET /api/pnl/history` | `{ daily, at, last_ts, curve }` |
| `POST /api/control/start` | `status=running` |
| `POST /api/control/pause` | `status=paused` |

Optional stubs (200 + empty/default) if something still hits them:

- `/api/orders`, `/api/events`, `/api/readiness`, `/api/forward-test`

### 6.1 State field policy

- **Real:** bank, pnl, equity, deploy limits, wins/losses, last_cycle, config knobs, mode=`paper`, strategy=`certainty_snipe_v1`
- **Stub zeros:** maker metrics, markouts, research_recorder, arbitrage_monitor, rival_monitor=`false`, rich calibration

`last_cycle`: `considered`, `signals`, `trades` (entries this cycle), `exits` (redeems), `skipped_reasons`, `timings_ms`, `ts`

## 7. Frontend impact (v1)

- **No redesign required** for first ship
- Copy tweaks later: labels “Oportunidades” / weather-specific strings may look odd for crypto — **allowed follow-up**, not blocking
- Proxy remains Vite → `127.0.0.1:8787`

## 8. Config (env)

| Env | Default | Meaning |
|-----|---------|---------|
| `SNIPE_BANK_USD` | 1000 | Paper bank |
| `SNIPE_ORDER_USD` | 25 | Fixed size |
| `SNIPE_MIN_ASK` | 0.98 | Entry threshold |
| `SNIPE_MAX_DEPLOY_USD` | 400 | Cap open notional |
| `SNIPE_MIN_ORDER_USD` | 5 | Floor when depth-capped |
| `SNIPE_POLL_SEC` | 3 | Cycle interval |
| `SNIPE_FEE_BPS` | 0 | Paper fee |
| `SNIPE_STATE_PATH` | `data/paper_state.json` | Persist path |
| `PORT` | 8787 | HTTP bind |

## 9. Risk & honesty

- Buying at 98¢+ has **thin edge**; paper proves plumbing and fill/redeem accounting, not guaranteed live EV
- Sports “late” defined primarily by **price**, not clock — same as BA26 recent tape
- No claim of copying BA26 size (~$170+ median); we intentionally use **$25**

## 10. Success criteria

1. `pnpm run dev` + backend → dashboard loads without API 500s  
2. With bot **running**, signals/positions update within ~1–2 cycles when ≥98¢ names exist  
3. On resolution, trip appears in **Apuestas cerradas** with win/loss matching redeem  
4. Bank/equity math: `equity ≈ bank + realized + unrealized`  
5. Pause stops new buys; redeems still process  

## 11. Test plan (minimal)

- Unit: share sizing, deploy cap, skip duplicate position, redeem win/loss PnL  
- Unit: universe classifiers (crypto up/down vs sports vs reject weather)  
- Integration: API `/state` and `/trades` shapes against a fixture store  
- Manual: run paper 15–30 min against live Gamma/CLOB

## 12. Implementation order (preview)

1. Scaffold package + config + store  
2. Polymarket client + classifiers  
3. Strategy entry/redeem  
4. Worker + API compat layer  
5. Smoke against dashboard  
6. README + start scripts for local paper (optional tunnel later)

---

**Approval gate:** Please read this file and reply **aprobado** (or list edits). After that, the implementation plan will be written under `docs/superpowers/plans/`.
