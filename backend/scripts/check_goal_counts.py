"""Print goal-detection counters from local /api/state."""
from __future__ import annotations

import json
import sys
import urllib.request

url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8787/api/state"
with urllib.request.urlopen(url, timeout=20) as resp:
    data = json.load(resp)

ext = data.get("sports_external") or {}
keys = [
    "goal_events",
    "flashscore_goal_events",
    "score_fallback_goal_events",
    "push_goal_events",
    "polymarket_goal_events",
    "gamma_goal_events",
    "ignored_goal_events",
    "push_connected",
    "active",
    "flashscore_enabled",
    "score_fallback_enabled",
    "last_goal_score",
    "last_goal_at",
    "last_goal_home",
    "last_goal_away",
]
print("sports_external:")
for key in keys:
    if key in ext:
        print(f"  {key}: {ext.get(key)}")

kick = ext.get("kickoff_shadow") or {}
print("kickoff_shadow:")
for key in ("goal_events", "enabled", "active"):
    if key in kick:
        print(f"  {key}: {kick.get(key)}")

# Also dump any goal_* keys we may have missed
extra = sorted(k for k in ext if "goal" in k.lower() and k not in keys)
if extra:
    print("other goal keys:")
    for key in extra:
        print(f"  {key}: {ext.get(key)}")
