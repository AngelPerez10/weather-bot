# Certainty Snipe Paper Bot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a greenfield paper backend that buys Polymarket outcomes at ask ≥ 0.98 (crypto Up/Down + late sports), holds to redeem, and serves the existing React dashboard `/api/*` contract.

**Architecture:** Python package `snipe_bot` with JSON state store, REST Polymarket clients (Gamma + CLOB), a 3s async worker loop, and FastAPI routes that return dashboard-compatible payloads (unused weather-era metrics stubbed to zeros).

**Tech Stack:** Python 3.11+, FastAPI, uvicorn, httpx, pydantic-settings, pytest; existing Vite React frontend unchanged for v1.

**Spec:** `docs/superpowers/specs/2026-07-31-certainty-snipe-paper-design.md`

## Global Constraints

- Paper only; bank **$1000**; order size **$25**; min ask **0.98**; max deploy **$400**; min order **$5**
- No SELL in v1; exit only via simulated redeem at $0/$1
- Bind HTTP to `0.0.0.0:$PORT` (default 8787)
- Dashboard hot path: `/api/health`, `/state`, `/positions`, `/signals`, `/trades`, `/pnl/history`, `/control/start|pause`
- Repo currently has **no `.git`** — Task 1 initializes git before any commit steps
- Do not revive weather strategy code; `backend/` starts empty

---

## File map

| Path | Responsibility |
|------|----------------|
| `backend/pyproject.toml` | Package metadata + deps |
| `backend/src/snipe_bot/__init__.py` | Package marker |
| `backend/src/snipe_bot/config.py` | Env settings |
| `backend/src/snipe_bot/models.py` | Dataclasses: Position, Fill, ClosedTrip, SignalRow |
| `backend/src/snipe_bot/store.py` | JSON persistence + equity/trade helpers |
| `backend/src/snipe_bot/universe.py` | Crypto/sports classifiers |
| `backend/src/snipe_bot/polymarket.py` | Gamma + CLOB HTTP |
| `backend/src/snipe_bot/strategy.py` | Entry + redeem |
| `backend/src/snipe_bot/worker.py` | Async loop |
| `backend/src/snipe_bot/compat_state.py` | Full BotState-shaped dict |
| `backend/src/snipe_bot/api.py` | FastAPI app + routes |
| `backend/src/snipe_bot/__main__.py` | CLI entry |
| `backend/tests/...` | Unit/API tests |
| `backend/.env.example` | Documented env |
| `README.md` | Replace weather docs with snipe paper runbook |

---

### Task 1: Scaffold package + git + config

**Files:**
- Create: `backend/pyproject.toml`
- Create: `backend/src/snipe_bot/__init__.py`
- Create: `backend/src/snipe_bot/config.py`
- Create: `backend/.env.example`
- Create: `backend/tests/test_config.py`
- Modify: `README.md` (replace weather intro with snipe paper quickstart)

**Interfaces:**
- Produces: `Settings` (pydantic-settings) with fields `bank_usd`, `order_usd`, `min_ask`, `max_deploy_usd`, `min_order_usd`, `poll_sec`, `fee_bps`, `state_path`, `host`, `port`
- Produces: `get_settings() -> Settings`

- [ ] **Step 1: Initialize git at repo root** (required — no `.git` today)

```bash
cd "c:/Users/angee/Documents/GitHub/Weather-bot"
git init
git add .gitignore
```

- [ ] **Step 2: Write failing config test**

```python
# backend/tests/test_config.py
from snipe_bot.config import Settings

def test_defaults_match_spec():
    s = Settings()
    assert s.bank_usd == 1000.0
    assert s.order_usd == 25.0
    assert s.min_ask == 0.98
    assert s.max_deploy_usd == 400.0
    assert s.min_order_usd == 5.0
    assert s.poll_sec == 3.0
    assert s.fee_bps == 0.0
```

- [ ] **Step 3: Run test — expect fail (package missing)**

Run: `cd backend && pip install -e ".[dev]" && pytest tests/test_config.py -v`  
Expected: fail until package exists (or import error)

- [ ] **Step 4: Create `pyproject.toml`**

```toml
[project]
name = "snipe-bot"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
  "fastapi>=0.115.0",
  "uvicorn[standard]>=0.32.0",
  "httpx>=0.27.0",
  "pydantic-settings>=2.6.0",
]

[project.optional-dependencies]
dev = ["pytest>=8.0", "pytest-asyncio>=0.24"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/snipe_bot"]

[tool.pytest.ini_options]
pythonpath = ["src"]
asyncio_mode = "auto"
```

- [ ] **Step 5: Implement `config.py`**

```python
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SNIPE_", env_file=".env", extra="ignore")

    bank_usd: float = 1000.0
    order_usd: float = 25.0
    min_ask: float = 0.98
    max_deploy_usd: float = 400.0
    min_order_usd: float = 5.0
    poll_sec: float = 3.0
    fee_bps: float = 0.0
    state_path: Path = Path("data/paper_state.json")
    host: str = "0.0.0.0"
    port: int = 8787
    gamma_url: str = "https://gamma-api.polymarket.com"
    clob_url: str = "https://clob.polymarket.com"

def get_settings() -> Settings:
    return Settings()
```

- [ ] **Step 6: Re-run test — expect PASS**

Run: `pytest tests/test_config.py -v`

- [ ] **Step 7: Write `.env.example` + minimal README quickstart** (paper commands using `python -m snipe_bot`)

- [ ] **Step 8: Commit**

```bash
git add backend README.md
git commit -m "feat: scaffold snipe_bot package and config defaults"
```

---

### Task 2: Domain models + JSON store

**Files:**
- Create: `backend/src/snipe_bot/models.py`
- Create: `backend/src/snipe_bot/store.py`
- Create: `backend/tests/test_store.py`

**Interfaces:**
- Consumes: `Settings.bank_usd`, `Settings.state_path`
- Produces:
  - `PaperStore(path, bank_usd)`
  - `PaperStore.status: Literal["running","paused","stopped"]`
  - `PaperStore.open_positions() -> list[Position]`
  - `PaperStore.record_buy(...)`, `PaperStore.record_redeem(...)`
  - `PaperStore.closed_trips() -> list[ClosedTrip]`
  - `PaperStore.equity_metrics() -> dict`
  - `PaperStore.trade_record() -> dict` with `wins`, `losses`
  - `PaperStore.pnl_history() -> dict` with `daily`, `at`, `last_ts`, `curve`
  - `PaperStore.save()` / load on init

- [ ] **Step 1: Write failing tests for buy + redeem PnL**

```python
# backend/tests/test_store.py
from pathlib import Path
from snipe_bot.store import PaperStore

def test_buy_then_redeem_win(tmp_path: Path):
    store = PaperStore(tmp_path / "s.json", bank_usd=1000.0)
    store.record_buy(
        market_id="m1", token_id="t1", outcome="Up",
        title="Bitcoin Up or Down", category="crypto_updown",
        price=0.99, notional_usd=25.0, ts=1_700_000_000,
    )
    assert store.deployed_usd() == 25.0
    trip = store.record_redeem(market_id="m1", outcome="Up", payout=1.0, ts=1_700_000_100)
    assert trip["result"] == "win"
    assert trip["pnl"] == pytest.approx(25.0 / 0.99 - 25.0, rel=1e-3)
    assert store.deployed_usd() == 0.0
    assert store.trade_record() == {"wins": 1, "losses": 0, "sells": 1}
```

(Import `pytest` in the test file.)

- [ ] **Step 2: Run — expect FAIL**

Run: `pytest tests/test_store.py::test_buy_then_redeem_win -v`

- [ ] **Step 3: Implement `models.py` + `store.py`**

Core behaviors:
- `record_buy`: shares = notional/price; fee = notional * fee_bps/10000; append fill; create/open position
- `record_redeem`: proceeds = shares * payout; pnl = proceeds - cost_basis - fees; append closed trip; clear position; update daily + curve
- Persist atomically (write temp file then replace)
- Loss redeem: payout 0 → `result=loss`

Also add test for loss redeem in same file.

- [ ] **Step 4: Run tests — expect PASS**

- [ ] **Step 5: Commit**

```bash
git add backend/src/snipe_bot/models.py backend/src/snipe_bot/store.py backend/tests/test_store.py
git commit -m "feat: paper store with buy and redeem accounting"
```

---

### Task 3: Universe classifiers

**Files:**
- Create: `backend/src/snipe_bot/universe.py`
- Create: `backend/tests/test_universe.py`

**Interfaces:**
- Produces: `classify_market(title: str, slug: str, event_slug: str) -> Literal["crypto_updown","sports","reject"]`

- [ ] **Step 1: Write classifier tests**

```python
from snipe_bot.universe import classify_market

def test_crypto_up_or_down():
    assert classify_market(
        "Bitcoin Up or Down - March 23, 9:20PM-9:25PM ET",
        "btc-updown-...",
        "btc-updown-...",
    ) == "crypto_updown"

def test_sports_nba():
    assert classify_market("Ace Bailey: Points O/U 16.5", "nba-...", "nba-tor-uta-2026-03-23") == "sports"

def test_reject_weather():
    assert classify_market(
        "Highest temperature in NYC on July 31",
        "highest-temperature-in-nyc...",
        "highest-temperature-in-nyc...",
    ) == "reject"
```

- [ ] **Step 2: Run — FAIL**

- [ ] **Step 3: Implement `universe.py`** with casefold keyword rules from the spec (up or down → crypto; nba/nfl/mlb/nhl/soccer/points/spread/o/u/moneyline/… → sports; temperature/temperatura → reject; else reject)

- [ ] **Step 4: PASS + commit**

```bash
git commit -am "feat: classify crypto up/down vs sports vs reject"
```

---

### Task 4: Polymarket REST client

**Files:**
- Create: `backend/src/snipe_bot/polymarket.py`
- Create: `backend/tests/test_polymarket_parse.py` (parse/helpers only; network optional)

**Interfaces:**
- Consumes: `Settings.gamma_url`, `Settings.clob_url`
- Produces:
  - `async def fetch_active_markets(client, settings) -> list[MarketCandidate]`
  - `async def fetch_best_ask(client, token_id: str) -> tuple[float | None, float]`  # ask, size
  - `async def fetch_resolution(client, condition_id: str) -> dict | None`  # payouts / closed flag
- `MarketCandidate` fields: `condition_id`, `token_id`, `outcome`, `title`, `slug`, `event_slug`, `category`

- [ ] **Step 1: Write parse helper tests** for extracting Yes/No or Up/Down token ids from a fixture Gamma market JSON blob (inline fixture in test file — do not hit network in CI)

- [ ] **Step 2: Implement `polymarket.py`**
  - Gamma: `GET /markets` or events search with `active=true&closed=false&limit=...` (paginate modestly, cap pages for v1)
  - Filter via `classify_market`
  - CLOB: `GET /price?token_id=&side=buy` or `/book?token_id=` — use best ask from book asks[0]
  - Resolution: Gamma market `closed` + `outcomePrices` / tokens winner

- [ ] **Step 3: Manual smoke (not CI):**

```bash
python -c "import asyncio, httpx; from snipe_bot.polymarket import fetch_active_markets; from snipe_bot.config import get_settings; ..."
```

- [ ] **Step 4: Commit**

```bash
git commit -am "feat: Gamma/CLOB client for snipe universe"
```

---

### Task 5: Strategy entry + redeem

**Files:**
- Create: `backend/src/snipe_bot/strategy.py`
- Create: `backend/tests/test_strategy.py`

**Interfaces:**
- Consumes: `PaperStore`, `Settings`, market candidates + asks
- Produces:
  - `def size_order(ask: float, ask_size: float, settings) -> float | None`  # notional or None
  - `async def run_cycle(store, settings, client) -> CycleResult` with counts: considered, signals, trades, exits, skipped_reasons

- [ ] **Step 1: Tests for sizing**

```python
from snipe_bot.config import Settings
from snipe_bot.strategy import size_order

def test_size_full_order():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    assert size_order(0.99, ask_size=1000, settings=s) == 25.0

def test_size_skip_below_min_ask():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    assert size_order(0.97, ask_size=1000, settings=s) is None

def test_size_depth_cap():
    s = Settings(order_usd=25, min_order_usd=5, min_ask=0.98)
    # 10 shares * 0.99 = 9.9 notional -> allowed (>=5)
    assert size_order(0.99, ask_size=10, settings=s) == pytest.approx(9.9)
```

- [ ] **Step 2: Test deploy cap + duplicate skip** using `PaperStore` in tmp_path and a fake candidate list (no network) by injecting a thin `run_entries(store, settings, candidates_with_asks)` function

- [ ] **Step 3: Implement strategy**
  - Entry when ask ≥ min_ask, notional from `size_order`, deploy/cash checks, no duplicate open
  - Redeem path: for each open position, if market resolved, `record_redeem` with payout 1 or 0

- [ ] **Step 4: PASS + commit**

```bash
git commit -am "feat: certainty-snipe entry sizing and redeem"
```

---

### Task 6: Worker loop

**Files:**
- Create: `backend/src/snipe_bot/worker.py`
- Create: `backend/tests/test_worker_control.py`

**Interfaces:**
- Produces: `class Worker` with `start()`, `pause()`, `status`, `last_cycle`, background `asyncio` task
- While running: every `poll_sec`, call `run_cycle`; always process redeems even when paused (per spec)

- [ ] **Step 1: Test start/pause toggles status without network** (mock `run_cycle`)

- [ ] **Step 2: Implement Worker**

- [ ] **Step 3: PASS + commit**

```bash
git commit -am "feat: async worker start/pause loop"
```

---

### Task 7: Compat state + FastAPI routes

**Files:**
- Create: `backend/src/snipe_bot/compat_state.py`
- Create: `backend/src/snipe_bot/api.py`
- Create: `backend/src/snipe_bot/__main__.py`
- Create: `backend/tests/test_api.py`

**Interfaces:**
- Produces: `create_app(store, worker, settings) -> FastAPI`
- `GET /api/health` → `{"ok": true}`
- `GET /api/state` → dashboard BotState shape via `build_state(...)`
- `GET /api/positions`, `/api/signals`, `/api/trades`, `/api/pnl/history`
- `POST /api/control/start|pause`
- Stubs: `/api/orders`→`[]`, `/api/events`→`[]`, `/api/readiness` / `/api/forward-test` minimal objects

- [ ] **Step 1: Write API tests with `TestClient`**

```python
from fastapi.testclient import TestClient
from snipe_bot.api import create_app
# wire store+worker with paused status, no network

def test_health_and_state_shape(client):
    assert client.get("/api/health").json()["ok"] is True
    body = client.get("/api/state").json()
    assert body["mode"] == "paper"
    assert body["strategy"] == "certainty_snipe_v1"
    assert body["bank_usd"] == 1000
    assert "execution_metrics" in body
    assert body["wins"] == 0
```

- [ ] **Step 2: Implement `compat_state.build_state`** — real pnl fields + zero stubs matching frontend required keys (`execution_metrics`, `maker_order_metrics`, `decision_calibration`, `opportunity_markouts`, `reward_quote_metrics`, `profile_metrics`, etc.)

- [ ] **Step 3: Implement routes + `__main__.py`**

```python
# __main__.py sketch
import uvicorn
from snipe_bot.config import get_settings
from snipe_bot.api import create_app
# construct store+worker, app = create_app(...), uvicorn.run(app, host=settings.host, port=int(os.getenv("PORT", settings.port)))
```

- [ ] **Step 4: PASS + commit**

```bash
git commit -am "feat: dashboard-compatible FastAPI surface"
```

---

### Task 8: End-to-end smoke with dashboard

**Files:**
- Modify: `frontend` only if a field is missing (prefer fix backend stubs first)
- Modify: `README.md` with exact run commands

- [ ] **Step 1: Run backend**

```bash
cd backend
pip install -e ".[dev]"
python -m snipe_bot
```

Expected: listening on `http://127.0.0.1:8787/api/health` → `{"ok":true}`

- [ ] **Step 2: Run frontend**

```bash
cd frontend
pnpm run dev -- --host 127.0.0.1 --port 5173
```

- [ ] **Step 3: Browser check**
  - Dashboard loads without connection error
  - Start bot from UI (or `POST /api/control/start`)
  - Within a few minutes, either signals appear or skipped_reasons show filters working
  - No sustained HTTP 500s

- [ ] **Step 4: Commit README smoke notes**

```bash
git commit -am "docs: paper snipe local runbook"
```

---

## Spec coverage checklist

| Spec requirement | Task |
|------------------|------|
| Bank 1000 / size 25 / min ask 0.98 / max deploy 400 | 1, 5 |
| Crypto + sports classifiers; reject weather | 3 |
| Paper buy at ask; no SELL; redeem | 2, 5 |
| Worker poll + pause still redeems | 6 |
| Dashboard API contract + stubs | 7 |
| Persist JSON state | 2 |
| Bind 0.0.0.0:$PORT | 7 |
| Success criteria / smoke | 8 |

## Placeholder scan

No TBD/TODO steps; tests include concrete asserts; Polymarket network details pinned to helper + manual smoke.

---

**Plan complete and saved to** `docs/superpowers/plans/2026-07-31-certainty-snipe-paper.md`.

**Two execution options:**

1. **Subagent-Driven (recommended)** — fresh subagent per task, review between tasks  
2. **Inline Execution** — implement in this session with checkpoints  

Which approach?
