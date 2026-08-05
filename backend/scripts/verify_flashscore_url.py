import json
import urllib.request

with urllib.request.urlopen("http://127.0.0.1:8787/api/state") as response:
    data = json.load(response)
matches = (data.get("last_cycle") or {}).get("watchlist_matches") or []
watch = data.get("sports_watchlist") or []
print("watch", [(w.get("id"), w.get("slug"), (w.get("query") or "")[:60]) for w in watch[:6]])
for m in matches[:6]:
    print("---")
    print("title", (m.get("title") or "")[:70])
    print("event_slug", m.get("event_slug"))
    print("watchlist_ids", m.get("watchlist_ids"))
