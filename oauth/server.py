#!/usr/bin/env python3
"""
L3 Triage Dashboard - JIRA OAUTH 2.0 version (independent of the local and token versions).

  http://127.0.0.1:8768/oauth/

Reads Jira's REST API through your own Atlassian OAuth 2.0 (3LO) app. Enter the app's client ID and secret in the page's
Settings and press Connect to Jira once: the server keeps a refresh token (macOS Keychain) and renews access by itself,
so nothing has to be pasted again while the dashboard keeps syncing (Atlassian rotates the refresh token on every use;
it lapses only after 90 days without any use, or if the app or your access is revoked).
Tickets are kept in data/cache.json and refreshed the first time the page is opened each day; Sync now refreshes on demand.
Standard library only (Python 3.8+). Run:  python3 server.py   (or double-click start.command)
"""
import base64
import datetime as dt
import gzip
import hmac
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODE = "oauth"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
PAGE_PATH = os.path.join(APP_DIR, "dashboard.html")
DATA_ROOT = os.environ.get("L3_DATA_DIR") or APP_DIR          # where data/ and the saved settings live
PORT = int(os.environ.get("L3_PORT") or 8768)
# Server deployment (all optional; without them it behaves as on a laptop: this computer only, no login)
HOST = os.environ.get("L3_HOST") or "127.0.0.1"               # 0.0.0.0 = listen on every network interface
ALLOWED_HOSTS = {h.strip().lower() for h in (os.environ.get("L3_ALLOWED_HOSTS") or "").split(",") if h.strip()} | {"127.0.0.1", "localhost"}
AUTH_USER = os.environ.get("L3_USER") or ""
AUTH_PASSWORD = os.environ.get("L3_PASSWORD") or ""
APP_ID = "l3-triage-dashboard/oauth/5"
DATA_FILE = os.path.join(DATA_ROOT, "data", "cache.json")
TOKEN_CONFIG = os.path.join(DATA_ROOT, "config.json")
KEYCHAIN_SERVICE = "l3-triage-dashboard-oauth"
# Atlassian OAuth 2.0 (3LO)
AUTH_BASE = (os.environ.get("L3_OAUTH_AUTH_BASE") or "https://auth.atlassian.com").rstrip("/")
API_BASE = (os.environ.get("L3_OAUTH_API_BASE") or "https://api.atlassian.com").rstrip("/")
OAUTH_SCOPES = "read:jira-work read:jira-user offline_access"     # offline_access = refresh token, so sign-in once
PUBLIC_URL = (os.environ.get("L3_PUBLIC_URL") or "").rstrip("/")   # on a server: the address people use, e.g. http://3.85.12.150:5059
ROW_VERSION = 3          # same as the Claude version: rows carry the status path used for L3 effectivity
FILE_VERSION = 4         # cache / export file layout: {version, meta, rows, customers[, settings, exportedAt, source]}

# Scope defaults (same as the page). Rules (holidays, shifts, L3 list...) default in the page itself.
SCOPE_DEFAULTS = {
    "cloud_id": "lambdatest.atlassian.net",
    "jql_base": "project = TE",
    "l3_field_id": "customfield_11102",
    "l3_field_name": "L3 triager",
    "customer_type_field_id": "customfield_10881",
    "customer_domain_field_id": "customfield_10922",
    "product_field_id": "customfield_10840",
    "exclude_customer_types": ["Free", "None"],
    "pending_status": "Pending RCA",
    "triaged_status": "Triaged",
    "history_days": 100,
    "tz_offset_minutes": 330,
}
SCOPE_TEXT_KEYS = ["cloud_id", "jql_base", "l3_field_id", "l3_field_name", "customer_type_field_id", "customer_domain_field_id",
                   "product_field_id", "pending_status", "triaged_status"]
LIST_KEYS = ["exclude_customer_types", "l3_triagers", "effective_statuses"]


# ----------------------------------------------------------------- small file helpers

def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, obj, private=False, compact=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, separators=(",", ":"))
        else:
            json.dump(obj, f, indent=2)
    os.replace(tmp, path)
    if private:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


# ----------------------------------------------------------------- settings (validated patch from the page)

def _hm_ok(v):
    try:
        h, m = str(v).strip().split(":")
        return 0 <= int(h) <= 24 and 0 <= int(m) <= 59 and len(m) == 2
    except ValueError:
        return False


def clean_settings(patch):
    """Validate a settings patch from the page. Returns (clean_dict, error_or_None)."""
    out = {}
    if not isinstance(patch, dict):
        return {}, "Settings must be an object."
    for k in LIST_KEYS:
        if k in patch:
            v = patch[k]
            if isinstance(v, str):
                v = [x.strip() for x in v.replace(",", "\n").splitlines()]
            if not isinstance(v, list):
                return {}, "%s must be a list." % k
            out[k] = [str(x).strip()[:120] for x in v if str(x).strip()][:200]
    if "holidays" in patch:
        hol = []
        for h in patch["holidays"] or []:
            try:
                d = dt.date.fromisoformat(str(h.get("date")))
            except (ValueError, AttributeError):
                return {}, "Holiday date not understood: %r (use YYYY-MM-DD)." % (h,)
            hol.append({"date": d.isoformat(), "name": str(h.get("name") or "Holiday")[:80]})
        out["holidays"] = sorted(hol, key=lambda x: x["date"])
    if "shifts" in patch:
        shifts = []
        for sh in patch["shifts"] or []:
            name = str((sh or {}).get("name") or "").strip()
            if not name:
                continue
            if not _hm_ok(sh.get("start")) or not _hm_ok(sh.get("end")):
                return {}, "Shift times for %s must be HH:MM (24-hour)." % name
            shifts.append({"name": name[:120], "start": str(sh["start"]).strip(), "end": str(sh["end"]).strip()})
        out["shifts"] = shifts
    if "history_days" in patch:
        try:
            out["history_days"] = max(14, min(400, int(patch["history_days"])))
        except (TypeError, ValueError):
            return {}, "Days of history must be a number."
    for k in SCOPE_TEXT_KEYS:
        if k in patch and str(patch[k]).strip():
            v = str(patch[k]).strip()[:500]
            if k == "cloud_id":
                v = v.replace("https://", "").replace("http://", "").split("/")[0]
            out[k] = v
    return out, None



def token_config():
    c = read_json(TOKEN_CONFIG, {}) or {}
    c.setdefault("settings", {})
    return c


def token_scope():
    """Scope + history settings the token sync needs."""
    cfg = dict(SCOPE_DEFAULTS)
    cfg.update({k: v for k, v in token_config()["settings"].items() if k in SCOPE_DEFAULTS})
    if not isinstance(cfg.get("exclude_customer_types"), list):
        cfg["exclude_customer_types"] = ["Free", "None"]
    return cfg


# ----------------------------------------------------------------- secrets (macOS Keychain, else config.json)

def keychain_available():
    return sys.platform == "darwin" and shutil.which("security") is not None


def _kc(args):
    return subprocess.run(["security"] + args, capture_output=True, text=True, timeout=10)


def secret_get(name):
    """A secret by name: macOS Keychain first, else config.json (private file)."""
    if keychain_available():
        try:
            out = _kc(["find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"])
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:
            pass
    return (token_config().get("secrets") or {}).get(name, "")


def secret_set(name, value):
    c = token_config()
    if keychain_available():
        try:
            out = _kc(["add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", name, "-w", value])
            if out.returncode == 0:
                if name in (c.get("secrets") or {}):
                    c["secrets"].pop(name)
                    write_json(TOKEN_CONFIG, c, private=True)
                return "keychain"
        except Exception:
            pass
    c.setdefault("secrets", {})[name] = value
    write_json(TOKEN_CONFIG, c, private=True)
    return "config"


def secret_del(name):
    if keychain_available():
        try:
            _kc(["delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name])
        except Exception:
            pass
    c = token_config()
    if name in (c.get("secrets") or {}):
        c["secrets"].pop(name)
        write_json(TOKEN_CONFIG, c, private=True)


def oauth_client():
    """(client_id, client_secret, where the secret is kept)."""
    c = token_config()
    cid = os.environ.get("L3_OAUTH_CLIENT_ID") or c.get("client_id") or ""
    if os.environ.get("L3_OAUTH_CLIENT_SECRET"):
        return cid, os.environ["L3_OAUTH_CLIENT_SECRET"], "environment"
    sec = secret_get("client_secret")
    return cid, sec, (c.get("secret_store") or "keychain") if sec else ""


def callback_url():
    return (PUBLIC_URL or "http://127.0.0.1:%d" % PORT) + "/oauth/callback"


# ----------------------------------------------------------------- Jira REST client

class JiraError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _ssl_context():
    try:
        import certifi  # optional
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def jira_base(cloud_id):
    base = os.environ.get("JIRA_BASE_URL") or cloud_id
    if not base.startswith("http"):
        base = "https://" + base
    return base.rstrip("/")


class Jira:
    def __init__(self, base_url, bearer):
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": "Bearer " + bearer, "Accept": "application/json", "Content-Type": "application/json"}
        self.ctx = _ssl_context() if self.base.startswith("https") else None

    def request(self, method, path, body=None, params=None, attempts=6):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        last = None
        for i in range(attempts):
            req = urllib.request.Request(url, data=data, method=method, headers=self.headers)
            try:
                with urllib.request.urlopen(req, timeout=90, context=self.ctx) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")[:600]
                if e.code == 429 or e.code >= 500:
                    last = JiraError(e.code, text)
                    time.sleep(min(float(e.headers.get("Retry-After") or (2 ** i)), 60))
                    continue
                raise JiraError(e.code, text)
            except urllib.error.URLError as e:
                reason = str(e.reason)
                if "CERTIFICATE_VERIFY_FAILED" in reason:
                    raise JiraError(0, "SSL certificate check failed. If Python came from python.org, run "
                                       "'Install Certificates.command' in its Applications folder, then retry.")
                last = JiraError(0, "Network error: %s" % reason)
                time.sleep(2 ** i)
        raise last

    def myself(self):
        return self.request("GET", "/rest/api/3/myself")

    def search(self, jql, fields, progress=None, limit=None):
        issues, token = [], None
        while True:
            body = {"jql": jql, "fields": fields, "maxResults": 100}
            if token:
                body["nextPageToken"] = token
            page = self.request("POST", "/rest/api/3/search/jql", body)
            issues.extend(page.get("issues", []))
            if progress:
                progress(len(issues))
            token = page.get("nextPageToken")
            if page.get("isLast", True) or not token or (limit and len(issues) >= limit):
                return issues

    def count(self, jql):
        return int(self.request("POST", "/rest/api/3/search/approximate-count", {"jql": jql}).get("count", 0))

    def bulk_changelogs(self, ids, field_ids, progress=None):
        """{issueId: [history, ...]} using POST /changelog/bulkfetch (1000 issues per call)."""
        out, done = {}, 0
        for start in range(0, len(ids), 1000):
            chunk, token, seen = ids[start:start + 1000], None, {}
            while True:
                body = {"issueIdsOrKeys": chunk, "fieldIds": field_ids, "maxResults": 10000}
                if token:
                    body["nextPageToken"] = token
                page = self.request("POST", "/rest/api/3/changelog/bulkfetch", body)
                for log in page.get("issueChangeLogs", []):
                    bucket = seen.setdefault(str(log.get("issueId")), {})
                    for h in log.get("changeHistories", []):
                        bucket[str(h.get("id")) + "|" + str(h.get("created", ""))] = h
                token = page.get("nextPageToken")
                if not token:
                    break
            for iid, hs in seen.items():
                out[iid] = list(hs.values())
            done += len(chunk)
            if progress:
                progress(done)
        return out

    def issue_changelog(self, issue_id):
        hist, start = [], 0
        while True:
            page = self.request("GET", "/rest/api/3/issue/%s/changelog" % issue_id, params={"startAt": start, "maxResults": 100})
            vals = page.get("values", [])
            hist.extend(vals)
            start += len(vals)
            if page.get("isLast", True) or not vals:
                return hist

    def per_issue_changelogs(self, ids, progress=None):
        out, done, lock = {}, [0], threading.Lock()

        def one(iid):
            h = self.issue_changelog(iid)
            with lock:
                out[str(iid)] = h
                done[0] += 1
                if progress:
                    progress(done[0])

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(one, ids))
        return out


def friendly_error(e):
    if e.status == 401:
        return str(e) if "Settings" in str(e) else "Jira rejected the sign-in (401). Open Settings and press Reconnect to Jira."
    if e.status == 403:
        return ("Jira returned 403 (no permission). The OAuth app needs the read:jira-work and read:jira-user scopes "
                "(developer console → Permissions), or your account can't see these tickets. Details: %s" % e)
    if e.status == 400:
        return "Jira rejected the request (400). Details: %s" % e
    return str(e) or "Jira request failed (%s)." % e.status


# ----------------------------------------------------------------- OAuth 2.0 (3LO): sign in once, then refresh by itself

def _http_json(url, body=None, bearer=None):
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60, context=_ssl_context() if url.startswith("https") else None) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise JiraError(e.code, e.read().decode("utf-8", "replace")[:400])
    except urllib.error.URLError as e:
        raise JiraError(0, "Network error: %s" % e.reason)


class Tok:
    lock = threading.Lock()
    access = ""
    expires = 0.0
    states = {}       # sign-in state -> expiry (one use each)


def _keep(res):
    if res.get("refresh_token"):
        secret_set("refresh_token", res["refresh_token"])   # Atlassian rotates it on every refresh: always keep the newest
    Tok.access = res.get("access_token") or ""
    Tok.expires = time.time() + int(res.get("expires_in") or 3600) - 120


def access_token():
    with Tok.lock:
        if Tok.access and time.time() < Tok.expires:
            return Tok.access
        cid, sec, _ = oauth_client()
        rt = secret_get("refresh_token")
        if not (cid and sec and rt):
            raise JiraError(401, "Not connected to Jira yet. Open Settings and press Connect to Jira.")
        try:
            res = _http_json(AUTH_BASE + "/oauth/token", {"grant_type": "refresh_token", "client_id": cid,
                                                          "client_secret": sec, "refresh_token": rt})
        except JiraError as e:
            if e.status in (400, 401, 403):
                raise JiraError(401, "The Jira sign-in has lapsed or was revoked. Open Settings and press Reconnect to Jira. (%s)" % e)
            raise
        _keep(res)
        return Tok.access


def resolve_site(token, host):
    sites = _http_json(API_BASE + "/oauth/token/accessible-resources", bearer=token) or []
    for r in sites:
        if urllib.parse.urlparse(r.get("url") or "").netloc.lower() == host.lower() or r.get("id") == host:
            return r
    seen = ", ".join(urllib.parse.urlparse(r.get("url") or "").netloc for r in sites) or "none"
    raise JiraError(403, "This sign-in can't reach %s (sites it can reach: %s). Reconnect with an account on that site, "
                         "and pick that site on Atlassian's consent screen." % (host, seen))


def jira_client(cfg):
    tok = access_token()
    c = token_config()
    if c.get("site_host") != cfg["cloud_id"] or not c.get("cloud_uuid"):
        site = resolve_site(tok, cfg["cloud_id"])
        c = token_config()
        c.update(cloud_uuid=site["id"], site_host=cfg["cloud_id"], site_url=site.get("url") or "")
        write_json(TOKEN_CONFIG, c, private=True)
    return Jira(API_BASE + "/ex/jira/" + c["cloud_uuid"], tok)


def oauth_connected():
    cid, sec, _ = oauth_client()
    return bool(cid and sec and secret_get("refresh_token"))


def authorize_url():
    cid, _, _ = oauth_client()
    now = time.time()
    for k in [k for k, v in Tok.states.items() if v < now]:
        Tok.states.pop(k, None)
    state = base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
    Tok.states[state] = now + 900
    q = {"audience": "api.atlassian.com", "client_id": cid, "scope": OAUTH_SCOPES, "redirect_uri": callback_url(),
         "state": state, "response_type": "code", "prompt": "consent"}
    return AUTH_BASE + "/authorize?" + urllib.parse.urlencode(q)


def finish_authorize(code, state):
    if not state or Tok.states.pop(state, 0) < time.time():
        raise JiraError(400, "The sign-in link expired or was already used. Press Connect to Jira again.")
    cid, sec, _ = oauth_client()
    res = _http_json(AUTH_BASE + "/oauth/token", {"grant_type": "authorization_code", "client_id": cid, "client_secret": sec,
                                                  "code": code, "redirect_uri": callback_url()})
    if not res.get("refresh_token"):
        raise JiraError(400, "Atlassian didn't return a refresh token, so the sign-in would expire within an hour.")
    with Tok.lock:
        _keep(res)
    cfg = token_scope()
    site = resolve_site(res["access_token"], cfg["cloud_id"])
    me = {}
    try:
        me = _http_json(API_BASE + "/ex/jira/%s/rest/api/3/myself" % site["id"], bearer=res["access_token"])
    except JiraError:
        pass
    c = token_config()
    c.update(cloud_uuid=site["id"], site_host=cfg["cloud_id"], site_url=site.get("url") or "", account=me.get("displayName") or "")
    write_json(TOKEN_CONFIG, c, private=True)
    State.auto_day = None


def jira_status():
    cid, sec, where = oauth_client()
    c = token_config()
    return {"clientId": cid, "hasSecret": bool(sec), "store": where, "hasToken": bool(cid and sec and secret_get("refresh_token")),
            "site": c.get("site_url") or c.get("site_host") or "", "account": c.get("account") or "",
            "callbackUrl": callback_url(), "keychain": keychain_available()}


# ----------------------------------------------------------------- one ticket -> one row (same as the Claude version)

def parse_ts(s):
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):          # bulkfetch gives epoch numbers (ms, or seconds in older responses)
        return int(s if s > 1e11 else s * 1000)
    s = str(s)
    if s.isdigit():
        return parse_ts(int(s))
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M%z"):
        try:
            return int(dt.datetime.strptime(s, fmt).timestamp() * 1000)
        except ValueError:
            continue
    try:
        return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _name(v):
    if isinstance(v, dict):
        return v.get("displayName") or v.get("name") or ""
    return v or ""


def _opt(v):
    if isinstance(v, list):
        return ", ".join(_opt(x) for x in v)
    if isinstance(v, dict):
        return v.get("value") or v.get("name") or v.get("displayName") or ""
    return v or ""


def analyze(issue, histories, cfg):
    f = issue.get("fields") or {}
    l3_id, l3_name = cfg["l3_field_id"].lower(), cfg["l3_field_name"].lower()
    pend, tri = cfg["pending_status"].lower(), cfg["triaged_status"].lower()
    created = parse_ts(f.get("created"))
    status = _name(f.get("status"))
    cur_l3 = _name(f.get(cfg["l3_field_id"]))
    cur_asg = _name(f.get("assignee"))
    s_ev, l_ev, a_ev = [], [], []
    for h in histories or []:
        t = parse_ts(h.get("created"))
        if t is None:
            continue
        au = _name(h.get("author"))
        for it in h.get("items") or []:
            fid, fn = (it.get("fieldId") or "").lower(), (it.get("field") or "").lower()
            e = (t, it.get("fromString") or "", it.get("toString") or "", au)
            if fid == "status" or (not fid and fn == "status"):
                s_ev.append(e)
            elif fid == l3_id or (not fid and fn == l3_name):
                l_ev.append(e)
            elif fid == "assignee" or (not fid and fn == "assignee"):
                a_ev.append(e)
    for ev in (s_ev, l_ev, a_ev):
        ev.sort(key=lambda e: e[0])
    initial = s_ev[0][1] if s_ev else status
    ps = created if initial.lower() == pend else None
    if ps is None:
        for e in s_ev:
            if e[2].lower() == pend:
                ps = e[0]
                break
    left_at = tr_at = None
    left_to = left_by = tr_by = ""
    path = []
    if ps is not None:
        for e in s_ev:
            if e[0] < ps:
                continue
            if left_at is None and e[1].lower() == pend and e[2].lower() != pend:
                left_at, left_to, left_by = e[0], e[2], e[3]
            if tr_at is None and e[2].lower() == tri:
                tr_at, tr_by = e[0], e[3]
        # status path from Pending RCA up to the first status past Triaged (customer vs developers)
        for e in s_ev:
            if e[0] < ps:
                continue
            path.append([e[0], e[1], e[2], e[3]])
            if e[2].lower() not in (pend, tri) or len(path) >= 20:
                break
    ct = f.get(cfg["customer_type_field_id"])
    return {
        "v": ROW_VERSION, "id": str(issue.get("id")), "key": issue.get("key"), "summary": str(f.get("summary") or "")[:220],
        "status": status, "assignee": cur_asg, "customerType": _opt(ct), "currentL3": cur_l3,
        "created": created, "updated": parse_ts(f.get("updated")), "pendingStart": ps,
        "leftPendingAt": left_at, "leftPendingTo": left_to, "leftPendingBy": left_by,
        "triagedAt": tr_at, "triagedBy": tr_by, "stHist": path,
        "l3Initial": l_ev[0][1] if l_ev else cur_l3, "l3Hist": [[e[0], e[2], e[3]] for e in l_ev],
        "asgInitial": a_ev[0][1] if a_ev else cur_asg, "asgHist": [[e[0], e[2]] for e in a_ev],
    }


def _list(v):
    if v is None or v == "":
        return []
    return [x for x in (str(_opt(i)).strip() for i in (v if isinstance(v, list) else [v])) if x]


def cust_row(issue, cfg):
    f = issue.get("fields") or {}
    return {"key": issue.get("key"), "summary": str(f.get("summary") or "")[:160], "created": parse_ts(f.get("created")),
            "status": _name(f.get("status")), "customerType": _opt(f.get(cfg["customer_type_field_id"])) or "None",
            "domains": _list(f.get(cfg["customer_domain_field_id"])), "products": _list(f.get(cfg["product_field_id"]))}


# ----------------------------------------------------------------- token sync

def q(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def cf_num(fid):
    return str(fid).replace("customfield_", "")


def l3_jql(cfg):
    return "(%s) AND status WAS %s AND cf[%s] is not EMPTY" % (cfg["jql_base"], q(cfg["pending_status"]), cf_num(cfg["l3_field_id"]))


def scope_key(cfg):
    return "|".join(str(x) for x in [ROW_VERSION, cfg["cloud_id"], cfg["jql_base"], cfg["l3_field_id"],
                                       cfg["customer_type_field_id"], cfg["pending_status"], cfg["triaged_status"]])


class State:
    lock = threading.Lock()
    syncing = False
    progress = {"phase": "idle", "message": ""}
    error = None
    auto_day = None    # one automatic attempt per day, so a bad token doesn't retry on every page load


def set_progress(phase, message):
    State.progress = {"phase": phase, "message": message}


def ist_day(ms_value, cfg):
    return (dt.datetime.fromtimestamp(ms_value / 1000.0, dt.timezone.utc)
            + dt.timedelta(minutes=int(cfg.get("tz_offset_minutes", 330)))).date()


def run_token_sync(since=None):
    cfg = token_scope()
    jira = jira_client(cfg)
    path = DATA_FILE
    cache = read_json(path, {}) or {}
    meta = cache.get("meta") or {}
    same = meta.get("scope") == scope_key(cfg)
    today = ist_day(time.time() * 1000, cfg)
    desired = since or (today - dt.timedelta(days=int(cfg["history_days"]))).isoformat()
    since = meta["since"] if same and meta.get("since") and meta["since"] < desired else desired
    old = {r.get("key"): r for r in cache.get("rows", [])}

    fields = ["summary", "created", "updated", "status", "assignee", cfg["l3_field_id"], cfg["customer_type_field_id"]]
    jql = l3_jql(cfg) + " AND created >= %s ORDER BY created DESC" % q(since)
    set_progress("search", "Finding tickets in Jira…")
    issues = jira.search(jql, fields, progress=lambda n: set_progress("search", "Found %d tickets…" % n))

    rows, need = {}, []
    for iss in issues:
        r, up = old.get(iss["key"]), parse_ts((iss.get("fields") or {}).get("updated"))
        if same and r and r.get("v") == ROW_VERSION and up is not None and r.get("updated") == up:
            rows[iss["key"]] = r
        else:
            need.append(iss)
    ids = [str(i["id"]) for i in need]
    prog = lambda n: set_progress("history", "Reading ticket history %d / %d…" % (n, len(ids)))
    hist, method = {}, "bulkfetch"
    if ids:
        prog(0)
        try:
            hist = jira.bulk_changelogs(ids, ["status", cfg["l3_field_id"], "assignee"], progress=prog)
        except JiraError as e:
            if e.status in (400, 403, 404, 405):
                method = "per-issue"
                hist = jira.per_issue_changelogs(ids, progress=prog)
            else:
                raise
    for iss in need:
        rows[iss["key"]] = analyze(iss, hist.get(str(iss["id"]), []), cfg)
    out_rows = sorted(rows.values(), key=lambda r: r.get("created") or 0, reverse=True)

    # every ticket per customer (not just L3), Free / None left out
    customers, cust_err = cache.get("customers") or [], None
    try:
        ex = [x for x in cfg["exclude_customer_types"] if x]
        cjql = "(%s) AND created >= %s" % (cfg["jql_base"], q(since))
        if ex:
            cjql += " AND cf[%s] not in (%s)" % (cf_num(cfg["customer_type_field_id"]), ", ".join(q(x) for x in ex))
        set_progress("customers", "Reading customer tickets…")
        found = jira.search(cjql + " ORDER BY created DESC", ["summary", "created", "status", cfg["customer_type_field_id"],
                                                               cfg["customer_domain_field_id"], cfg["product_field_id"]],
                            progress=lambda n: set_progress("customers", "Customer tickets: %d…" % n))
        customers = [r for r in (cust_row(i, cfg) for i in found) if r["created"] is not None]
    except JiraError as e:
        cust_err = "Customer tickets couldn't be read: " + friendly_error(e)
    out = {"version": FILE_VERSION, "source": "L3 Triage Performance (Jira OAuth)",
           "meta": {"version": ROW_VERSION, "scope": scope_key(cfg), "since": since, "syncedAt": int(time.time() * 1000),
                    "inProgress": False, "tickets": len(out_rows), "read": len(need), "method": method},
           "rows": out_rows, "customers": customers,
           "customersMeta": {"since": since, "syncedAt": int(time.time() * 1000), "tickets": len(customers)}}
    if cust_err:
        out["customersError"] = cust_err

    write_json(path, out, compact=True)
    return out


def start_token_sync(since=None):
    with State.lock:
        if State.syncing:
            return False
        State.syncing, State.error = True, None

    def work():
        try:
            out = run_token_sync(since)
            n = out["meta"]["read"]
            set_progress("done", "Read %d changed ticket%s" % (n, "" if n == 1 else "s") if n else "Nothing changed")
        except JiraError as e:
            State.error = friendly_error(e)
            set_progress("error", State.error)
        except Exception as e:  # pragma: no cover
            traceback.print_exc()
            State.error = "Unexpected error: %s" % e
            set_progress("error", State.error)
        finally:
            State.syncing = False

    threading.Thread(target=work, daemon=True).start()
    return True


def maybe_daily_refresh():
    """First open of the day (IST): refresh the token copy in the background; the saved copy is served meanwhile."""
    if State.syncing:
        return True
    if not oauth_connected():
        return False
    cfg = token_scope()
    meta = (read_json(DATA_FILE, {}) or {}).get("meta") or {}
    today = ist_day(time.time() * 1000, cfg)
    stale = (not meta.get("syncedAt") or meta.get("scope") != scope_key(cfg) or ist_day(meta["syncedAt"], cfg) < today)
    if stale and State.auto_day != today:
        State.auto_day = today
        return start_token_sync()
    return False



# ----------------------------------------------------------------- data file served to the page (gzip kept in memory)

_mem = {}


def data_bytes(path):
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    m = _mem.get(path)
    if not m or m["mtime"] != mtime:
        with open(path, "rb") as f:
            raw = f.read()
        m = {"mtime": mtime, "raw": raw, "gz": gzip.compress(raw, 6)}
        _mem[path] = m
    return m



# ----------------------------------------------------------------- http

MAX_IMPORT = 200 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "L3TriageDashboard/5"

    def log_message(self, fmt, *args):
        pass

    def _host_ok(self):
        return "*" in ALLOWED_HOSTS or (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower() in ALLOWED_HOSTS

    def _auth_ok(self):
        """HTTP Basic login when L3_USER / L3_PASSWORD are set."""
        if not AUTH_PASSWORD:
            return True
        h = self.headers.get("Authorization") or ""
        if h.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(h[6:]).decode("utf-8", "replace").partition(":")
                if hmac.compare_digest(user, AUTH_USER) and hmac.compare_digest(pw, AUTH_PASSWORD):
                    return True
            except ValueError:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="L3 Triage Dashboard", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)


    def _rest(self):
        """Path after /local, or None for any other path."""
        path = urllib.parse.urlparse(self.path).path
        if path == "/" + MODE or path.startswith("/" + MODE + "/"):
            return path[len(MODE) + 1:]
        return None

    def _redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden host"})
        path = urllib.parse.urlparse(self.path).path
        if path == "/__app":
            return self._send(200, {"app": APP_ID})
        if not self._auth_ok():
            return
        rest = self._rest()
        if rest is None:
            return self._redirect("/%s/" % MODE) if path in ("/", "/index.html") else self._send(404, {"error": "not found"})
        if rest == "":
            return self._redirect("/%s/" % MODE)
        if rest in ("/", "/index.html"):
            with open(PAGE_PATH, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if rest == "/api/config":
            return self._send(200, self.config())
        if rest == "/api/data":
            extra = self.before_data()
            m = data_bytes(DATA_FILE)
            if m is None:
                return self._send(200, {"rows": [], "meta": None}, extra=extra)
            if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                extra["Content-Encoding"] = "gzip"
                return self._send(200, m["gz"], extra=extra)
            return self._send(200, m["raw"], extra=extra)
        return self.get_more(rest)

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-L3-Dashboard") != "1":
            return self._send(403, {"error": "forbidden"})
        if not self._auth_ok():
            return
        rest = self._rest()
        if rest is None:
            return self._send(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_IMPORT:
            return self._send(413, {"error": "That file is too large."})
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._send(400, {"error": "That isn't valid JSON."})
        if rest == "/api/settings":
            clean, err = clean_settings(body)
            if err:
                return self._send(400, {"error": err})
            return self._send(200, {"settings": self.save_settings(clean)})
        return self.post_more(rest, body)

    # ---- token version only
    def config(self):
        return {"mode": "oauth", "settings": token_config()["settings"], "dataFile": "oauth/data/cache.json", "jira": jira_status()}

    def before_data(self):
        return {"X-Refreshing": "1" if maybe_daily_refresh() else "0"}

    def save_settings(self, clean):
        c = token_config()
        c["settings"].update(clean)
        write_json(TOKEN_CONFIG, c, private=True)
        return c["settings"]

    def get_more(self, rest):
        if rest == "/api/status":
            return self._send(200, {"syncing": State.syncing, "progress": State.progress, "error": State.error})
        if rest == "/callback":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            err = (q.get("error_description") or q.get("error") or [""])[0]
            if not err:
                try:
                    finish_authorize((q.get("code") or [""])[0], (q.get("state") or [""])[0])
                except JiraError as e:
                    err = str(e) if e.status == 400 else friendly_error(e)
            return self._redirect("/oauth/?" + (urllib.parse.urlencode({"oauth_error": err}) if err else "connected=1"))
        return self._send(404, {"error": "not found"})

    def post_more(self, rest, body):
        if rest == "/api/sync":
            since = body.get("since")
            if since:
                try:
                    since = dt.date.fromisoformat(since).isoformat()
                except ValueError:
                    return self._send(400, {"error": "since must be YYYY-MM-DD"})
            started = start_token_sync(since or None)
            return self._send(202, {"started": started, "syncing": True})

        if rest == "/api/setup":
            cid = str(body.get("client_id") or "").strip()
            sec = str(body.get("client_secret") or "").strip()
            if not cid:
                return self._send(400, {"error": "Enter the client ID from the developer console (your app → Settings)."})
            c = token_config()
            if cid != c.get("client_id"):
                secret_del("refresh_token")          # a sign-in belongs to one app
                c.pop("account", None)
            c["client_id"] = cid
            if body.get("cloud_id"):
                c["settings"]["cloud_id"] = str(body["cloud_id"]).replace("https://", "").replace("http://", "").split("/")[0]
            write_json(TOKEN_CONFIG, c, private=True)
            if sec:
                store = secret_set("client_secret", sec)
                c = token_config()
                c["secret_store"] = store
                write_json(TOKEN_CONFIG, c, private=True)
            if not oauth_client()[1]:
                return self._send(400, {"error": "Enter the client secret too (your app → Settings → Secret)."})
            return self._send(200, {"authorizeUrl": authorize_url()})

        if rest == "/api/disconnect":
            secret_del("refresh_token")
            with Tok.lock:
                Tok.access, Tok.expires = "", 0.0
            c = token_config()
            c.pop("account", None)
            write_json(TOKEN_CONFIG, c, private=True)
            return self._send(200, {"jira": jira_status()})

        if rest in ("/api/jira/count", "/api/jira/search"):
            if not oauth_connected():
                return self._send(400, {"error": "Connect Jira in Settings first."})
            jql = str(body.get("jql") or "").strip()
            if not jql:
                return self._send(400, {"error": "jql is required"})
            try:
                jira = jira_client(token_scope())
                if rest.endswith("count"):
                    return self._send(200, {"count": jira.count(jql)})
                fields = [str(x) for x in (body.get("fields") or ["summary", "created", "status"])][:20]
                return self._send(200, {"issues": jira.search(jql, fields, limit=2000)})
            except JiraError as e:
                return self._send(400, {"error": friendly_error(e)})

        return self._send(404, {"error": "not found"})



def main():
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    if HOST not in ("127.0.0.1", "localhost", "::1") and not AUTH_PASSWORD and os.environ.get("L3_ALLOW_NO_LOGIN") != "1":
        print("Refusing to listen on %s without a login. Set L3_USER and L3_PASSWORD "
              "(or L3_ALLOW_NO_LOGIN=1 if something in front of this server already asks for one)." % HOST)
        sys.exit(1)
    url = "http://%s:%d/%s/" % ("127.0.0.1" if HOST in ("0.0.0.0", "::") else HOST, PORT, MODE)
    try:
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/__app" % PORT, timeout=3) as r:
                if json.loads(r.read()).get("app") == APP_ID:
                    print("Already running: " + url)
                    webbrowser.open(url)
                    return
        except Exception:
            pass
        print("Port %d is busy (another program, or an older copy of the dashboard, is using it).\n"
              "Close its Terminal window, or run:  lsof -ti tcp:%d | xargs kill\nthen start again." % (PORT, PORT))
        sys.exit(1)
    print("L3 Triage Dashboard (Jira API token)\n  %s\nKeep this window open. Ctrl+C to stop." % url)
    if not os.environ.get("L3_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
