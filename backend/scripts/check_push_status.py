#!/usr/bin/env python3
import json
import urllib.request

with urllib.request.urlopen("http://127.0.0.1:8787/api/state", timeout=15) as resp:
    d = json.load(resp)
ext = d.get("sports_external") or {}
print("status", d.get("status"))
print("enabled", ext.get("enabled"))
print("active", ext.get("active"))
print("deferred", ext.get("deferred_until_start"))
print("push_connected", ext.get("push_connected"))
print("push_http", ext.get("push_http_status"))
print("last_error", ext.get("last_error"))
print("watch_targets", ext.get("watch_targets"))
print("watched_events", ext.get("watched_events"))
wl = d.get("sports_watchlist") or []
print("watchlist_count", len(wl))
for item in wl[:12]:
    print(" -", item.get("query"), item.get("slug"))
