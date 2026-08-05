#!/bin/bash
set -euo pipefail
SITE=$(/opt/certainty-snipe-bot/venv/bin/python - <<'PY'
import pathlib
import snipe_bot
print(pathlib.Path(snipe_bot.__file__).parent)
PY
)
install -m 644 /tmp/sports.py /opt/certainty-snipe-bot/backend/src/snipe_bot/sports.py
install -m 644 /tmp/sports.py "$SITE/sports.py"
systemctl restart certainty-snipe-bot
sleep 3
systemctl is-active certainty-snipe-bot
/opt/certainty-snipe-bot/venv/bin/python - <<'PY'
import json, time, urllib.request
# Wait for first cycle
time.sleep(2)
for i in range(6):
    with urllib.request.urlopen("http://127.0.0.1:8787/api/state", timeout=15) as resp:
        data = json.load(resp)
    matches = (data.get("last_cycle") or {}).get("watchlist_matches") or []
    for match in matches:
        print(
            i,
            "period=", match.get("period"),
            "elapsed=", match.get("elapsed"),
            "source=", match.get("source"),
            "live=", match.get("live"),
        )
    if not matches:
        print(i, "no matches")
    time.sleep(1.0)
PY
