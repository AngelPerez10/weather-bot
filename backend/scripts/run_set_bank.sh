#!/bin/bash
set -euo pipefail
systemctl stop certainty-snipe-bot
/opt/certainty-snipe-bot/venv/bin/python /tmp/set_bank_300.py
chown snipebot:snipebot /var/lib/certainty-snipe-bot/paper_state.json
systemctl start certainty-snipe-bot
sleep 2
systemctl is-active certainty-snipe-bot
/opt/certainty-snipe-bot/venv/bin/python /tmp/check_bank.py
