# L3 Triage Dashboard

Measures how L3 triagers handle TE tickets: pick time, triage time (Pending RCA → Triaged), L3 Effectivity (sent back to
the customer without a developer), idle time, untouched hours, and tickets raised per customer.

Three independent versions, each complete in its own folder (own server, page, data, settings and deploy files).
They share no files and can run at the same time:

| Folder | Address | Reads Jira with | Expires? |
|---|---|---|---|
| [`local/`](local/README.md) | http://127.0.0.1:8765/local/ | nothing: imports a file exported from the Claude version | n/a |
| [`token/`](token/README.md) | http://127.0.0.1:8766/token/ | your Jira API token | when the token expires or is revoked |
| [`oauth/`](oauth/README.md) | http://127.0.0.1:8768/oauth/ | your Atlassian OAuth 2.0 app (sign in once) | no, while it's used at least every 90 days |

Port 8767 is left free for the SF SLA dashboard.

## Running

Requirements: Python 3.8 or newer (macOS: `xcode-select --install`). No packages to install.

**Claude version** (no install): open the artifact in Claude. It reads Jira through your Atlassian connector and
refreshes itself on the first open each day. Press **Export** to save `cache.json` for the local version.

**Local copy**
1. `local/start.command` (double-click) or `cd local && python3 server.py`
2. Open http://127.0.0.1:8765/local/ → **Sync now** → choose the `cache.json` exported from Claude → **Import**.

**Jira API token**
1. `token/start.command` or `cd token && python3 server.py`
2. Open http://127.0.0.1:8766/token/ → **Settings** → Jira email + API token → **Save**. It syncs.

**Jira OAuth**
1. In developer.atlassian.com → your app: scopes `read:jira-work`, `read:jira-user`; callback URL
   `http://127.0.0.1:8768/oauth/callback`. Copy the Client ID and Secret.
2. `oauth/start.command` or `cd oauth && python3 server.py`
3. Open http://127.0.0.1:8768/oauth/ → **Settings** → Client ID + secret → **Connect to Jira** → approve. It syncs.

**On a server (Linux, systemd)**, for any version (`<v>` = local, token or oauth):
```
sudo useradd --system l3dash
sudo git clone https://github.com/mykaustubh/l3-triage-dashboard /opt/l3-triage-dashboard
sudo mkdir -p /var/lib/l3-dashboard/<v> && sudo chown l3dash /var/lib/l3-dashboard/<v>
sudo cp /opt/l3-triage-dashboard/<v>/deploy/l3-<v>.env.example /etc/l3-<v>.env      # edit: port, address, login
sudo cp /opt/l3-triage-dashboard/<v>/deploy/l3-<v>.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now l3-<v>
```
Example ports: local 5057, token 5058, oauth 5059. Open the port in the firewall / security group, and always set
`L3_USER` / `L3_PASSWORD` (the server refuses to listen publicly without a login). For OAuth also set `L3_PUBLIC_URL`
and add `<L3_PUBLIC_URL>/oauth/callback` in the developer console.

Data (`*/data/`), saved settings and `config.json` files stay on the machine and are not in git.
