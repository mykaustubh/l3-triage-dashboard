# L3 Triage Dashboard: Jira OAuth version

**http://127.0.0.1:8768/oauth/**

Reads Jira through your own Atlassian OAuth 2.0 (3LO) app. You sign in once; after that the server renews access by
itself, so nothing expires the way a pasted API token does. Everything this version needs is in this folder.

## One-time setup in the Atlassian developer console (developer.atlassian.com → your app)

1. **Permissions → Jira API**: `read:jira-work` and `read:jira-user` (classic scopes). Nothing else is needed.
2. **Authorization → OAuth 2.0 (3LO) → Callback URLs**: add exactly
   `http://127.0.0.1:8768/oauth/callback`
   (on a server also add `<L3_PUBLIC_URL>/oauth/callback`, e.g. `http://3.85.12.150:5059/oauth/callback`). Save changes.
3. **Settings**: copy the Client ID and Secret. Keep the app private (Distribution: not sharing) if only you sign in.

## Run

1. Double-click `start.command` (or `python3 server.py`). Keep the Terminal window open.
2. Open http://127.0.0.1:8768/oauth/ → **Settings** → paste Client ID and Client secret → **Connect to Jira**.
3. Approve on Atlassian's page (pick the lambdatest site). You come back to the dashboard and it syncs.

The client secret and the sign-in (refresh token) are kept in the macOS Keychain (service `l3-triage-dashboard-oauth`),
or in `config.json` (private file) where there is no Keychain, e.g. on a Linux server.

## How long the sign-in lasts

Access tokens last an hour; the server swaps them using the refresh token, and Atlassian hands out a new refresh
token each time (the newest is always saved). The sign-in only lapses if it isn't used for 90 days, if you remove the
app's access in your Atlassian account, if the app's secret is rotated, or if you lose access to Jira. The dashboard
syncs at least once on each day you open it, so in normal use it never needs a reconnect. If it ever does, the page
says so: **Settings → Reconnect to Jira**.

## Files

```
start.command          double-click to start
server.py              Python 3.8+, standard library only
dashboard.html         the page (same as the Claude version)
config.json            client ID, settings, Jira site (created on first Save; secrets here only without Keychain)
data/cache.json        tickets read from Jira
deploy/                systemd unit + env example for running it on a server
```

## On a server

See `deploy/l3-oauth.env.example`: `L3_HOST`, `L3_PORT` (default 8768), `L3_ALLOWED_HOSTS`, `L3_USER` / `L3_PASSWORD`,
`L3_DATA_DIR`, and **`L3_PUBLIC_URL`** (the address people use; the callback is `<L3_PUBLIC_URL>/oauth/callback`).
Optionally `L3_OAUTH_CLIENT_ID` / `L3_OAUTH_CLIENT_SECRET` instead of entering them in Settings.
Plain HTTP: limit who can reach the port, or put HTTPS in front of it (then use the https address as `L3_PUBLIC_URL`).
