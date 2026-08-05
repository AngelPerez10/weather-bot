#!/usr/bin/env python3
import json
import urllib.request

with urllib.request.urlopen("http://127.0.0.1:8787/api/state", timeout=15) as resp:
    data = json.load(resp)
ext = data.get("sports_external") or {}
cycle = data.get("last_cycle") or {}
print("status", data.get("status"))
print("push", ext.get("push_connected"), "active", ext.get("active"))
print("trigger", cycle.get("trigger"))
print("cycle_ms", (cycle.get("timings_ms") or {}).get("cycle"))
print("matches", len(cycle.get("watchlist_matches") or []))
print(
    "goals",
    {
        "flashscore": ext.get("flashscore_goal_events"),
        "espn": ext.get("score_fallback_goal_events"),
        "push": ext.get("push_goal_events"),
        "poly": ext.get("polymarket_goal_events"),
        "gamma": ext.get("gamma_goal_events"),
    },
)
