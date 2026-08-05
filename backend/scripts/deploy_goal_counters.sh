#!/bin/bash
set -euo pipefail
SITE=$(/opt/certainty-snipe-bot/venv/bin/python - <<'PY'
import pathlib
import snipe_bot
print(pathlib.Path(snipe_bot.__file__).parent)
PY
)
for name in sports.py worker.py; do
  install -m 644 "/tmp/$name" "/opt/certainty-snipe-bot/backend/src/snipe_bot/$name"
  install -m 644 "/tmp/$name" "$SITE/$name"
done
systemctl restart certainty-snipe-bot
sleep 2
systemctl is-active certainty-snipe-bot
/opt/certainty-snipe-bot/venv/bin/python /tmp/check_goal_counts.py
