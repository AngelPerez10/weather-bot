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
curl -s -X POST http://127.0.0.1:8787/api/control/start >/dev/null || true
sleep 5
systemctl is-active certainty-snipe-bot
ps -o pid,etime,pcpu,pmem,cmd -C python | head -5
/opt/certainty-snipe-bot/venv/bin/python /tmp/check_bot_brief.py
/opt/certainty-snipe-bot/venv/bin/py-spy dump --pid "$(pgrep -f 'python -m snipe_bot' | head -1)" 2>&1 | head -25
