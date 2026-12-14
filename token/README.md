# L3 Triage Dashboard: Jira API token version

**http://127.0.0.1:8766/token/**

Reads Jira directly with your API token. Everything this version needs is in this folder; it doesn't use anything from `../local`.

## Start

Double-click `start.command` (or run `python3 server.py`). Keep the Terminal window open while you use it.
If the port is busy, an older copy is still running: close its Terminal window, or run `lsof -ti tcp:8766 | xargs kill`.

## Connect Jira

Press **Settings**, enter your Jira email and API token, Save. The token is checked with Jira, then stored in the
macOS Keychain (service `l3-triage-dashboard`), not in a file. Data refreshes the first time you open the page each day;
**Sync now** refreshes it on demand. If your organisation blocks API tokens, Jira answers 401/403 and the page says so.

**Export** saves `cache.json`, which the local version can import.

## Files

```
start.command          double-click to start
server.py              Python 3.8+, standard library only
dashboard.html         the page (same as the Claude version)
config.json            email + settings saved from this page (created on first Save)
config.example.json    shape of config.json
data/cache.json        tickets read with the token
deploy/                systemd unit + env example for running it on a server
```

## On a server

Configured with environment variables (see `deploy/l3-token.env.example`):
`L3_HOST`, `L3_PORT` (default 8766), `L3_ALLOWED_HOSTS`, `L3_USER` / `L3_PASSWORD`, `L3_DATA_DIR`,
and `JIRA_EMAIL` / `JIRA_API_TOKEN` (preferred over saving them in Settings). Plain HTTP: limit who can reach the port.
