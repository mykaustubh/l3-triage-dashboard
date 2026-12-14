# L3 Triage Dashboard: local copy

**http://127.0.0.1:8765/local/**

Reads a copy of the data exported from the Claude version. Never contacts Jira and needs no API token.
Everything this version needs is in this folder; it doesn't use anything from `../token`.

## Start

Double-click `start.command` (or run `python3 server.py`). Keep the Terminal window open while you use it.
If the port is busy, an older copy is still running: close its Terminal window, or run `lsof -ti tcp:8765 | xargs kill`.

## Keeping it fresh

1. Open the Claude version (it refreshes itself the first time you open it each day) and press **Export**. It saves `cache.json`.
2. Here, press **Sync now**, choose that file, press **Import**. The previous copy is kept as `data/cache.previous.json`.

Or copy the file to `data/cache.json` yourself and use **Sync now → Reload from folder**.
The report runs up to 00:00 of the day the copy was read from Jira (today 00:00 when it's fresh).

## Files

```
start.command        double-click to start
server.py            Python 3.8+, standard library only
dashboard.html       the page (same as the Claude version)
data/cache.json      the imported export
settings.json        settings saved from this page (created on first Save)
deploy/              systemd unit + env example for running it on a server
```

## On a server

Configured with environment variables (see `deploy/l3-local.env.example`):
`L3_HOST` (e.g. `0.0.0.0`), `L3_PORT` (default 8765), `L3_ALLOWED_HOSTS` (the address people type),
`L3_USER` / `L3_PASSWORD` (browser login, required when not on 127.0.0.1), `L3_DATA_DIR` (where `data/` and `settings.json` live).
Plain HTTP: limit who can reach the port, or put HTTPS in front of it.
