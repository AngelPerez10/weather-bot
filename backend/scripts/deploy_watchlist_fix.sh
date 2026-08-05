#!/bin/bash
set -euo pipefail
SITE=$(/opt/certainty-snipe-bot/venv/bin/python - <<'PY'
import pathlib
import snipe_bot
print(pathlib.Path(snipe_bot.__file__).parent)
PY
)
install -m 644 /tmp/polymarket.py /opt/certainty-snipe-bot/backend/src/snipe_bot/polymarket.py
install -m 644 /tmp/polymarket.py "$SITE/polymarket.py"
# Keep operator intent: if it was running, restart into running.
WAS_RUNNING=$(curl -s http://127.0.0.1:8787/api/state | /opt/certainty-snipe-bot/venv/bin/python -c 'import sys,json; print(json.load(sys.stdin).get("status",""))' || true)
systemctl restart certainty-snipe-bot
sleep 2
if [ "$WAS_RUNNING" = "running" ]; then
  curl -s -X POST http://127.0.0.1:8787/api/control/start >/dev/null || true
  sleep 3
fi
systemctl is-active certainty-snipe-bot
/opt/certainty-snipe-bot/venv/bin/python - <<'PY'
import json, time, urllib.request
time.sleep(2)
t0=time.perf_counter()
with urllib.request.urlopen('http://127.0.0.1:8787/api/state', timeout=20) as r:
    d=json.load(r)
print('status', d.get('status'), 'state_ms', round((time.perf_counter()-t0)*1000,1))
print('watchlist', len(d.get('sports_watchlist') or []))
print('matches', len((d.get('last_cycle') or {}).get('watchlist_matches') or []))
for m in (d.get('last_cycle') or {}).get('watchlist_matches') or []:
    print('-', m.get('event_slug'), 'live=', m.get('live'), 'score=', m.get('score'), 'reason=', m.get('entry_block_reason'))
PY
