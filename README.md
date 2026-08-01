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
- OpenAPI docs: `http://127.0.0.1:8787/docs`

Copy `backend/.env.example` to `backend/.env` to override defaults. All settings
use the `SNIPE_` prefix (bank 1000, order 25, min_ask 0.98, max_deploy 400,
min_order 5, poll 3s, fee_bps 0).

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
