#!/usr/bin/env python3
import json
import urllib.request

with urllib.request.urlopen("http://127.0.0.1:8787/api/state", timeout=15) as resp:
    d = json.load(resp)
print(
    "status=", d.get("status"),
    "bank=", d.get("bank_usd"),
    "equity=", d.get("equity"),
    "realized=", d.get("realized_pnl"),
)
