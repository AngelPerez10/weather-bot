# Flashscore global board goal feed

## Goal
Poll Flashscore's global soccer live board every ~1s and treat score changes as active goal triggers (same path as ESPN), without voiding existing paper positions.

## Decision
- Role: **active trigger** (can wake buys alone).
- Scope: **global board** one request for all live football; match watchlist by team names.
- Keep LDU paper fill unchanged.

## Design
- Parallel poller beside ESPN inside `SportradarFeed` (or sibling loop), `source=flashscore`.
- Endpoint: `https://global.flashscore.ninja/2/x/feed/f_1_0_2_es_1` with `X-Fsign` (same public header the site uses).
- Parse encoded feed records → home/away/score/live/period; map onto watchlist via existing `_target_for_teams`.
- Score delta → `goal_signal` + snapshot merge into `_fallback_snapshots` (or dedicated `_flashscore_snapshots` merged in `snapshot_for`).
- Config: `sports_flashscore_enabled`, `sports_flashscore_poll_sec` (default 1.0), URL/sign defaults.
- Health: `flashscore_*` fields under `sports_external`.
- Tests: parse sample feed chunk + goal detection on score change.

## Non-goals
- Per-match `mid` polling.
- Scraping HTML match pages.
- Dual-confirm before buy.
