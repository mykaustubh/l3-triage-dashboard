#!/usr/bin/env python3
"""
L3 Triage Dashboard - LOCAL COPY version (independent of the token version).

  http://127.0.0.1:8765/local/

Reads data/cache.json: a file exported from the Claude version (Export button). Never contacts Jira, needs no API token.
Sync now in the page imports a newer export. Settings saved in the page go to settings.json next to this file.
Standard library only (Python 3.8+). Run:  python3 server.py   (or double-click start.command)
"""
import base64
import datetime as dt
import gzip
import hmac
import json
import os
import shutil
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODE = "local"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
PAGE_PATH = os.path.join(APP_DIR, "dashboard.html")
DATA_ROOT = os.environ.get("L3_DATA_DIR") or APP_DIR          # where data/ and the saved settings live
PORT = int(os.environ.get("L3_PORT") or 8765)
# Server deployment (all optional; without them it behaves as on a laptop: this computer only, no login)
HOST = os.environ.get("L3_HOST") or "127.0.0.1"               # 0.0.0.0 = listen on every network interface
ALLOWED_HOSTS = {h.strip().lower() for h in (os.environ.get("L3_ALLOWED_HOSTS") or "").split(",") if h.strip()} | {"127.0.0.1", "localhost"}
AUTH_USER = os.environ.get("L3_USER") or ""
AUTH_PASSWORD = os.environ.get("L3_PASSWORD") or ""
APP_ID = "l3-triage-dashboard/local/5"
DATA_FILE = os.path.join(DATA_ROOT, "data", "cache.json")
SETTINGS_FILE = os.path.join(DATA_ROOT, "settings.json")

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



def local_settings():
    return read_json(SETTINGS_FILE, {}) or {}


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

    # ---- local copy only
    def config(self):
        return {"mode": "local", "settings": local_settings(), "dataFile": "local/data/cache.json"}

    def before_data(self):
        return {}

    def save_settings(self, clean):
        s = local_settings()
        s.update(clean)
        write_json(SETTINGS_FILE, s)
        return s

    def get_more(self, rest):
        return self._send(404, {"error": "not found"})

    def post_more(self, rest, body):
        if rest == "/api/import":
            if not isinstance(body, dict) or not isinstance(body.get("rows"), list):
                return self._send(400, {"error": "That file has no ticket rows. Choose the cache.json saved by the Export button."})
            bad = [r for r in body["rows"][:50] if not isinstance(r, dict) or "key" not in r or "created" not in r]
            if bad:
                return self._send(400, {"error": "The rows in that file don't look like dashboard data."})
            if os.path.exists(DATA_FILE):
                shutil.copyfile(DATA_FILE, os.path.join(os.path.dirname(DATA_FILE), "cache.previous.json"))
            write_json(DATA_FILE, body, compact=True)
            return self._send(200, {"tickets": len(body["rows"])})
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
    print("L3 Triage Dashboard (Local copy)\n  %s\nKeep this window open. Ctrl+C to stop." % url)
    if not os.environ.get("L3_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
