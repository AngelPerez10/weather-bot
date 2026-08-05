#!/usr/bin/env python3
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

STATE = Path("/var/lib/certainty-snipe-bot/paper_state.json")
BANK = 300.0

data = json.loads(STATE.read_text(encoding="utf-8"))
data["bank_usd"] = BANK
data["equity_high_water"] = BANK
# Keep a clean baseline if we just reset metrics.
data.setdefault("realized_pnl", 0.0)
temp = STATE.with_suffix(STATE.suffix + ".tmp")
temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
temp.replace(STATE)

print(f"wrote bank_usd={BANK} to {STATE}")
