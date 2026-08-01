# Snipe Paper Bot

Paper-trading bot for Polymarket certainty snipe opportunities. Monitors
high-confidence asks and simulates fills without live credentials.

## Quickstart (paper)

From the repo root:

```powershell
cd backend
python -m venv venv
venv\Scripts\activate
pip install -e ".[dev]"
python -m snipe_bot
```

API: `http://localhost:8787` · docs: `http://localhost:8787/docs`

Copy `backend/.env.example` to `backend/.env` to override defaults. All settings
use the `SNIPE_` prefix (bank 1000, order 25, min_ask 0.98, max_deploy 400,
min_order 5, poll 3s, fee_bps 0).

## Frontend monitor

```powershell
cd frontend
pnpm install
pnpm run dev
```

Monitor: `http://localhost:5173` (Vite + React + Tailwind)

## Structure

```text
backend/   Python snipe_bot package, paper engine, FastAPI
frontend/  Vite + React monitor (unchanged)
```

State persists to `backend/data/paper_state.json` (ephemeral on Render).
