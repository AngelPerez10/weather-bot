#!/bin/bash
set -euo pipefail
SITE=$(ls -d /opt/certainty-snipe-bot/backend/.venv/lib/python*/site-packages/snipe_bot 2>/dev/null | head -1)
if [ -z "${SITE:-}" ]; then
  SITE=$(python3 -c 'import snipe_bot, pathlib; print(pathlib.Path(snipe_bot.__file__).parent)')
fi
echo "SITE=$SITE"
cp /tmp/sports.py /tmp/strategy.py /opt/certainty-snipe-bot/backend/src/snipe_bot/
cp /tmp/sports.py /tmp/strategy.py "$SITE/"
systemctl restart certainty-snipe-bot
sleep 2
systemctl is-active certainty-snipe-bot
# Restore running desk if it was active before restart left it paused
STATUS=$(curl -s http://127.0.0.1:8787/api/state | python3 -c 'import sys,json; print(json.load(sys.stdin).get("status",""))')
echo "status=$STATUS"
if [ "$STATUS" = "paused" ] || [ "$STATUS" = "stopped" ]; then
  curl -s -X POST http://127.0.0.1:8787/api/control/start >/dev/null || true
  sleep 1
fi
python3 - <<'PY'
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8787/api/state") as r:
    d = json.load(r)
ms = d.get("watchlist_matches") or []
print("status", d.get("status"), "matches", len(ms))
for m in ms[:6]:
    print((m.get("title") or "")[:70], m.get("flashscore_match_id"), m.get("flashscore_url"))
PY
