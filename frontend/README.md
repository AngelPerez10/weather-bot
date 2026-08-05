# Certainty Snipe Dashboard

Vite + React + Tailwind monitor for the Polymarket Certainty Snipe paper bot.
Polls the FastAPI backend every second and exposes paper start/pause controls.

## Desarrollo conectado al VPS

Usa únicamente `pnpm`. Primero abre un túnel SSH al backend remoto:

```powershell
ssh -i "$env:USERPROFILE\.ssh\quantvps_polymarket" `
  -N -L 8787:127.0.0.1:8787 `
  root@85.137.171.163
```

En otra terminal ejecuta el panel:

## Dev

```bash
# Terminal 1 — backend
cd backend
venv\Scripts\activate
python -m snipe_bot

# Terminal 2 — frontend
cd frontend
pnpm install
pnpm run dev -- --host 127.0.0.1
```

Open http://localhost:5173

Vite proxies `/api` → `http://127.0.0.1:8787`. Optional override: `VITE_API_URL` in `.env`.

## Build

```bash
pnpm run typecheck
pnpm run build
```
