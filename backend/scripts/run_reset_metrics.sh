#!/bin/bash
set -euo pipefail
STATE=/var/lib/certainty-snipe-bot/paper_state.json
SCRIPT=/opt/certainty-snipe-bot/backend/scripts/reset_paper_metrics.py

systemctl stop certainty-snipe-bot
sleep 1
BACKUP=$(/opt/certainty-snipe-bot/venv/bin/python "$SCRIPT" --path "$STATE")
chown snipebot:snipebot "$STATE" "$BACKUP"
systemctl start certainty-snipe-bot
sleep 2
systemctl is-active certainty-snipe-bot
echo "BACKUP=$BACKUP"
/opt/certainty-snipe-bot/venv/bin/python - <<'PY'
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8787/api/state", timeout=15) as resp:
    d = json.load(resp)
ext = d.get("sports_external") or {}
print("status:", d.get("status"))
print("bank_usd:", d.get("bank_usd"))
print("realized_pnl:", d.get("realized_pnl"))
print("wins/losses:", d.get("wins"), d.get("losses"))
print("open_positions:", d.get("open_positions"))
print("goal feeds:", {
    "flashscore": ext.get("flashscore_goal_events"),
    "espn": ext.get("score_fallback_goal_events"),
    "push": ext.get("push_goal_events"),
    "polymarket": ext.get("polymarket_goal_events"),
    "gamma": ext.get("gamma_goal_events"),
})
PY
