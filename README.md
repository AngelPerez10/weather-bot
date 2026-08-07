# Snipe Paper Bot

Paper-trading bot for Polymarket certainty snipe opportunities. Monitors
high-confidence asks and simulates fills without live credentials.

## Quickstart (paper)

Run these from the repo root in **PowerShell** (Windows). All backend commands
assume you are in `backend/`.

```powershell
cd backend
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python -m snipe_bot
```

Expected: API listening on `http://127.0.0.1:8787`

- Health: `Invoke-RestMethod http://127.0.0.1:8787/api/health` → `{"ok":true}`
- OpenAPI docs are disabled by default. Set `SNIPE_API_DOCS_ENABLED=true`
  only for local development.

Copy `backend/.env.example` to `backend/.env` to override defaults. All settings
use the `SNIPE_` prefix (bank 1000, order 25, min_ask 0.98, max_deploy 400,
min_order 2.5, fallback poll 0.1s). Paper fills honor CLOB V2's taker fee
curve whenever Gamma marks a market `feesEnabled`.

To enable the optional low-latency soccer feed, set
`SNIPE_SPORTRADAR_API_KEY` in the environment file. The bot keeps Polymarket
as the execution source and uses Sportradar Push only for live score/goal
timing. The `/api/state` response exposes `sports_external` without exposing
the API key. The Soccer Push entitlement must be enabled on the Sportradar
Realtime/trial account.

KickoffAPI is currently a comparison-only source. It performs one global
`fixtures?live=all` request for all watched matches, not one request per match.
The paid Pro target is a 1.5-second interval; the free-plan safety budget stays
at 80 requests/day until the upgrade is confirmed. After upgrading, set:

```text
SNIPE_KICKOFF_SHADOW_POLL_SEC=1.5
SNIPE_KICKOFF_SHADOW_DAILY_BUDGET=95000
SNIPE_KICKOFF_HOT_LANE_ENABLED=true
```

The 95,000 cap leaves headroom below KickoffAPI Pro's published 100,000 daily
allowance. Keep `SNIPE_KICKOFF_HOT_LANE_ENABLED=false` until its latency is
measured against the primary feed. Once enabled, a Kickoff score change wakes
the same in-memory goal lane as Sportradar; it still cannot place live orders.

## Strategies

**Sports certainty snipe** is the only executable strategy in this build. The
bot watches operator-curated soccer fixtures on the manual watchlist and
simulates paper fills when high-confidence asks appear after confirmed goals.

The **Crypto Up/Down lane was removed** entirely (not disabled). Bitcoin,
Ethereum, and similar short-window markets are no longer classified or traded.

**Underround** scans only the automatic MLB slate for binary complementary
outcome underrounds. The manual soccer fixtures are isolated in the confirmed-
goal strategy and never enter this monitor. It scores edge after estimated
taker fees and publishes counters on `/api/state.arbitrage_monitor`. Binary
hits can create an atomic two-leg paper package after a simulated 150 ms order
latency and a fresh-book validation. It never places live orders.

The underround universe also discovers every canonical MLB game in the current
US Eastern slate automatically (`series_id=3`). It includes game moneyline,
spreads/run line, full-game totals and team totals, while excluding First-5,
NRFI, extra-innings props, other leagues and season futures. This MLB lane is
independent from the operator-managed soccer goal watchlist.

Configure the shadow monitor with these environment variables (see
`backend/.env.example`):

```text
SNIPE_ARB_MONITOR_ENABLED=true
SNIPE_ARB_TAKER_FEE_RATE=0.05
SNIPE_ARB_EDGE_BUFFER=0.005
SNIPE_ARB_NEAR_MISS_SLACK=0.01
SNIPE_ARB_SHADOW_NOTIONAL_USD=25
SNIPE_ARB_SCAN_EVERY_SEC=2.5
SNIPE_ARB_MLB_DAILY_ENABLED=true
SNIPE_ARB_MLB_REFRESH_SEC=60
```

The project is not live-ready yet: the execution mode is paper-only, the
authenticated order path and settlement reconciliation still need a dedicated
live implementation, and Polymarket currently reports the VPS public IP as
geoblocked. Do not enable real execution until those checks are green.

## Security boundary

The backend binds to `127.0.0.1` by default and is intended to be reached from
the local dashboard through an SSH tunnel. A non-loopback `SNIPE_HOST` is
rejected unless `SNIPE_DASHBOARD_TOKEN` contains at least 32 characters.
Mutating control/watchlist routes require that token whenever it is configured;
set the same value as `VITE_DASHBOARD_TOKEN` in the local frontend environment.
Never commit either environment file or paste API keys/private keys into the
dashboard. On the VPS keep `/etc/certainty-snipe-bot.env` owned by root and mode
`0600`.

`SNIPE_LIVE_EXECUTION_ENABLED=true` intentionally fails startup in this build.
This prevents a configuration typo from turning the paper engine into a live
trader before authenticated execution, geoblock preflight, idempotency and
reconciliation are implemented and tested.

The dashboard also has a manual soccer watchlist. Add a team matchup, event
slug, or full Polymarket event URL; exact URLs/slugs receive a direct Gamma
lookup even when the event has little volume. The list persists separately at
`SNIPE_WATCHLIST_PATH` and never changes paper accounting or forces an order.

## Frontend monitor

Start the backend first, then in a second terminal:

```powershell
cd frontend
pnpm install
pnpm run dev
```

Monitor: `http://127.0.0.1:5173` (Vite + React + Tailwind)

Vite proxies `/api/*` to `http://127.0.0.1:8787`, so the dashboard talks to the
local backend without CORS setup. Use **Start** / **Pause** in the UI (or
`POST /api/control/start` and `POST /api/control/pause`) to run the paper loop.

## Structure

```text
backend/   Python snipe_bot package, paper engine, FastAPI
frontend/  Vite + React monitor (unchanged)
```

State persists to `backend/data/paper_state.json` (ephemeral on Render).
