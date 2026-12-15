"""Renews the Windscribe ephemeral port-forward ("matching" port: external = internal)
and keeps Gluetun and qBittorrent in sync with it.

- Windscribe: GET / DELETE / POST on https://api.windscribe.com/EphPortForwarding
  (requests captured from the browser; the RESPONSE format is parsed heuristically).
- Gluetun: PUT /v1/portforward {"ports": [N]} (documented in the control server wiki).
- qBittorrent: WebUI API v2 (listen_port).
- Optional web UI (WEBUI_PORT): port status and settings.

Stdlib only: runs in python:3-alpine with nothing to install.
ALWAYS start with MODE=check (read-only).

Getting WS_AUTH_HASH
--------------------
The script authenticates with your Windscribe web session, so it needs the
session auth hash of a logged-in windscribe.com session:

1. Open a private / incognito window and log in at https://windscribe.com.
2. Open the developer tools (F12) and go to the Network tab.
3. Open the Port Forwarding page of your account (ephemeral port section)
   and find a request to api.windscribe.com/EphPortForwarding.
4. Copy the value after "Bearer " in its Authorization header (it is also sent
   as session_auth_hash in the body of POST / DELETE requests). You can also
   find the same value in the site's cookies (Application / Storage tab).
5. Close the private window WITHOUT logging out. Logging out invalidates the
   session, and the hash stops working.

Use a private window so this session is separate from your everyday one: logging
out or clearing cookies in your normal browser won't kill it. Treat the hash like
a password; it gives access to your Windscribe account.
"""
import collections
import hashlib
import hmac
import http.cookiejar
import http.cookies
import itertools
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = os.getenv("WS_API", "https://api.windscribe.com/EphPortForwarding")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
FORCE = os.getenv("FORCE_RENEW", "0") == "1"  # force a renewal on the first pass

STATE = os.getenv("STATE_PATH", "/data/state.json")
CONFIG_PATH = os.getenv("CONFIG_PATH", "/data/config.json")  # settings saved from the web UI
WEBUI_PORT = int(os.getenv("WEBUI_PORT", "8787"))  # 0 = web UI disabled
WEBUI_PASSWORD = os.getenv("WEBUI_PASSWORD", "")
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# ---------- settings ----------
# Priority: config.json (web UI) > environment variable > default.
FIELDS = [
    # key, type, default, group, label, hint
    ("MODE", "choice", "check", "General", "Mode",
     "check = read-only, once = single pass then exit, loop = keep running"),
    ("WS_AUTH_HASH", "secret", "", "Windscribe", "Session auth hash",
     "session_auth_hash from a logged-in windscribe.com session"),
    ("GLUETUN_URL", "str", "", "Gluetun", "Control server URL", "e.g. http://gluetun:8000; leave empty to skip"),
    ("GLUETUN_API_KEY", "secret", "", "Gluetun", "API key", "Sent as X-API-Key"),
    ("GLUETUN_RESTART", "bool", False, "Gluetun", "Restart VPN after a port change", ""),
    ("QBIT_URL", "str", "", "qBittorrent", "WebUI URL", "e.g. http://gluetun:8080; leave empty to skip"),
    ("QBIT_API_KEY", "secret", "", "qBittorrent", "API key", "qBittorrent 5.2.0+, replaces username/password"),
    ("QBIT_USER", "str", "", "qBittorrent", "Username", "Older versions only"),
    ("QBIT_PASS", "secret", "", "qBittorrent", "Password", "Older versions only"),
    ("RENEW_MARGIN_HOURS", "num", 24, "Timing", "Renew before expiry", "hours"),
    ("RENEW_EVERY_DAYS", "num", 6, "Timing", "Fallback renewal interval", "days, used if expiry can't be read"),
    ("CHECK_EVERY_HOURS", "num", 6, "Timing", "Windscribe check interval", "hours"),
    ("LOCAL_POLL_SECONDS", "num", 300, "Timing", "Gluetun / qBittorrent sync interval", "seconds"),
    ("RETRY_DELAY_MINUTES", "num", 60, "Timing", "Back-off after an error", "minutes"),
]
CHOICES = {"MODE": ["check", "once", "loop"]}
CFG, SOURCE = {}, {}
CFG_LOCK = threading.Lock()


def cast(kind, v):
    if kind == "bool":
        return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
    if kind == "num":
        return float(v)
    return str(v).strip()


def read_saved():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def load_config():
    saved = read_saved()
    with CFG_LOCK:
        for key, kind, default, *_ in FIELDS:
            if key in saved:
                raw, src = saved[key], "saved"
            elif os.getenv(key) is not None:
                raw, src = os.getenv(key), "env"
            else:
                raw, src = default, "default"
            try:
                val = cast(kind, raw)
            except (TypeError, ValueError):
                val, src = cast(kind, default), "default"
            if key.endswith("_URL"):
                val = val.rstrip("/")
            CFG[key], SOURCE[key] = val, src


def save_config(changes):
    """Validate and merge into config.json. An empty secret means unchanged."""
    kinds = {f[0]: f[1] for f in FIELDS}
    saved = read_saved()
    for key, val in changes.items():
        if key not in kinds:
            raise ValueError(f"Unknown setting: {key}")
        kind = kinds[key]
        if kind == "secret" and val in ("", None):
            continue
        try:
            val = cast(kind, val)
        except (TypeError, ValueError):
            raise ValueError(f"{key}: invalid value")
        if kind == "num" and val <= 0:
            raise ValueError(f"{key}: must be greater than 0")
        if key in CHOICES and val not in CHOICES[key]:
            raise ValueError(f"{key}: must be one of {', '.join(CHOICES[key])}")
        if key.endswith("_URL") and val and not re.match(r"^https?://", val):
            raise ValueError(f"{key}: must start with http:// or https://")
        saved[key] = val
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(saved, f, indent=2)
    os.replace(tmp, CONFIG_PATH)
    load_config()


def num(key, mult=1):
    return CFG[key] * mult


# ---------- shared state (loop <-> web UI) ----------
LOGS = collections.deque(maxlen=200)
LOG_IDS = itertools.count(1)
RUN = threading.local()  # .cur = the loop pass being logged; unset in web UI threads


def new_run(kind):
    """One pass of the main loop: the web UI shows its log entries as a single card.

    Step values: None (not reached), ok, unchanged, mismatch, paused, off, error.
    Every key is set up front: web UI threads serialize this dict while the loop updates it.
    """
    RUN.cur = {"id": next(LOG_IDS), "kind": kind, "reason": "", "old": None, "port": None, "done": False,
               "read": None, "delete": None, "create": None, "gluetun": None, "qbit": None}
    return RUN.cur


STATUS = {
    "started": time.time(),
    "port": None, "internal": None, "expires": None, "renew_at": None,
    "next_check": None, "last_check": None, "renewed": None,
    "windscribe": {"ok": None, "msg": "Waiting for first check", "at": None},
    "gluetun": {"ok": None, "msg": "", "at": None},
    "qbit": {"ok": None, "msg": "", "at": None},
    "renewing": False,
}
retry_at = {"gluetun": 0.0, "qbit": 0.0}
WAKE = threading.Event()
CHECK_NOW = threading.Event()
RENEW_NOW = threading.Event()
# Minimum seconds between manual actions from the web UI, so Windscribe never gets hammered.
MANUAL_GAP = {"check": 30, "renew": 300}
LAST_MANUAL = {"check": 0.0, "renew": 0.0}


def log(msg, level="info", src="app", text=None, title=None, ui=True):
    """Print a plain line to stdout and keep a structured entry for the web UI.

    level: info, ok, warn, error. src: app, windscribe, gluetun, qbit, webui.
    text / title: wording for the web UI. ui=False: stdout only.
    """
    now = time.time()
    if ui:
        LOGS.append({"id": next(LOG_IDS), "at": now, "level": level, "src": src,
                     "title": title, "text": text or msg, "run": getattr(RUN, "cur", None)})
    print(f"{datetime.fromtimestamp(now):%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def redact(txt):
    out = txt
    for key in ("WS_AUTH_HASH", "GLUETUN_API_KEY", "QBIT_API_KEY", "QBIT_PASS"):
        s = CFG.get(key)
        if s:
            out = out.replace(s, "XXX").replace(urllib.parse.quote(s, safe=""), "XXX")
    return out


# ---------- Windscribe ----------
def ws(method, extra=None):
    h = CFG["WS_AUTH_HASH"]
    body = None
    headers = {
        "Authorization": f"Bearer {h}",
        "Origin": "https://windscribe.com",
        "Referer": "https://windscribe.com/",
        "User-Agent": UA,
        "Accept": "*/*",
    }
    if method != "GET":
        body = urllib.parse.urlencode({"session_auth_hash": h, **(extra or {})}).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(API, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Windscribe {method} HTTP {e.code}: {redact(e.read().decode(errors='replace')).strip()[:300]}")
    log(f"Windscribe {method} -> {redact(txt)[:800]}", ui=False)
    try:
        return json.loads(txt)
    except ValueError:
        return {"_raw": txt}


def walk(o, path=""):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from walk(v, f"{path}.{k}".lower())
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from walk(v, f"{path}[{i}]")
    else:
        yield path, o


def to_epoch(v):
    try:
        n = float(v)
        if n > 1e12:
            e = n / 1000
        elif n > 1e9:
            e = n
        else:
            e = time.time() + n  # seconds remaining
    except (TypeError, ValueError):
        e = None
        if isinstance(v, str):
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                try:
                    e = datetime.strptime(v[:19], fmt).replace(tzinfo=timezone.utc).timestamp()
                    break
                except ValueError:
                    pass
    if e is not None and not (time.time() - 86400 < e < time.time() + 8 * 86400):
        return None  # not plausible for a 7-day port
    return e


def parse_info(j):
    """Heuristic: the exact response format is not confirmed. -> (external, internal, expiry)"""
    port = internal = exp = start = None
    for p, v in walk(j):
        key = p.split(".")[-1]
        try:
            n = int(v)
        except (TypeError, ValueError):
            n = None
        if n and 1 <= n <= 65535 and "int" in key and internal is None:
            internal = n
        elif n and 1024 <= n <= 65535 and port is None and re.search(r"ext|port", key):
            port = n
        if exp is None and re.search(r"expir|ttl|until", key):
            exp = to_epoch(v)
        if start is None and key == "start_ts":  # actual format observed: {"data":{"epf":{"ext","int","start_ts"}}}
            try:
                start = float(v)
            except (TypeError, ValueError):
                pass
    if exp is None and start and start > 1e9:
        exp = start + 7 * 86400  # an ephemeral port lasts 7 days
        if not (time.time() - 86400 < exp < time.time() + 8 * 86400):
            exp = None
    return port, internal, exp


# ---------- Gluetun ----------
def gt(method, path, payload=None):
    headers = {"Content-Type": "application/json"}
    if CFG["GLUETUN_API_KEY"]:
        headers["X-API-Key"] = CFG["GLUETUN_API_KEY"]
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(CFG["GLUETUN_URL"] + path, body, headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            txt = r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        msg = e.read().decode(errors="replace").strip()[:200]
        if e.code == 401:
            msg = ("unauthorized: check the Gluetun API key, and that its role in Gluetun's auth config "
                   "allows GET /v1/portforward and PUT /v1/portforward")
        raise RuntimeError(f"Gluetun {method} {path} HTTP {e.code}: {msg}")
    return json.loads(txt) if txt.strip() else {}


def gt_ports():
    cur = gt("GET", "/v1/portforward")
    return cur.get("ports") or ([cur["port"]] if cur.get("port") else [])


def ensure_gluetun(port, dry):
    ports = gt_ports()
    if ports == [port]:
        return True, f"Forwarding {port}"
    if dry:
        return False, f"Forwarding {ports or 'nothing'}, expected {port} (read-only mode)"
    gt("PUT", "/v1/portforward", {"ports": [port]})
    after = gt_ports()
    if after != [port]:
        raise RuntimeError(f"PUT accepted but GET /v1/portforward returns {after} (expected [{port}])")
    log(f"Gluetun: forwarded port {ports} -> [{port}]", "ok", "gluetun",
        text=f"Forwarded port {', '.join(map(str, ports)) or 'none'} -> {port}")
    if CFG["GLUETUN_RESTART"]:
        gt("PUT", "/v1/vpn/status", {"status": "stopped"})
        time.sleep(3)
        gt("PUT", "/v1/vpn/status", {"status": "running"})
        log("Gluetun: VPN connection restarted", "ok", "gluetun", text="VPN connection restarted")
    return True, f"Forwarding {port} (updated from {ports or 'nothing'})"


# ---------- qBittorrent ----------
def qbit_session():
    url = CFG["QBIT_URL"]
    hdr = {"Referer": url}
    if CFG["QBIT_API_KEY"]:
        # qBittorrent >= 5.2.0: Authorization: Bearer <key>, no login or cookie at all.
        hdr["Authorization"] = f"Bearer {CFG['QBIT_API_KEY']}"
        opener = urllib.request.build_opener()
    else:
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        login = urllib.request.Request(
            url + "/api/v2/auth/login",
            urllib.parse.urlencode({"username": CFG["QBIT_USER"], "password": CFG["QBIT_PASS"]}).encode(),
            hdr,
        )
        resp = opener.open(login, timeout=15)
        body = resp.read().strip()
        # Older versions: HTTP 200 with body "Ok.". Newer versions: HTTP 204, empty body,
        # success shown by the SID cookie (urlopen already raises HTTPError on 4xx/5xx).
        if body not in (b"", b"Ok.") or not any(c.name.startswith("QBT_SID") for c in cj):
            raise RuntimeError(f"qBittorrent login rejected (HTTP {resp.status}, body={body[:50]!r})")
    return opener, hdr


def ensure_qbit(port, dry):
    url = CFG["QBIT_URL"]
    opener, hdr = qbit_session()
    req = urllib.request.Request(url + "/api/v2/app/preferences", headers=hdr)
    cur = json.loads(opener.open(req, timeout=15).read())
    if cur.get("listen_port") == port and not cur.get("upnp"):
        return True, f"Listening on {port}"
    if dry:
        return False, f"Listening on {cur.get('listen_port')}, expected {port} (read-only mode)"
    prefs = {"listen_port": port, "random_port": False, "upnp": False}
    setp = urllib.request.Request(
        url + "/api/v2/app/setPreferences",
        urllib.parse.urlencode({"json": json.dumps(prefs)}).encode(),
        hdr,
    )
    opener.open(setp, timeout=15).read()
    log(f"qBittorrent: listen port {cur.get('listen_port')} -> {port}", "ok", "qbit",
        text=f"Listen port {cur.get('listen_port')} -> {port}")
    return True, f"Listening on {port} (updated from {cur.get('listen_port')})"


def guarded(name, fn, port, dry):
    """A failure pauses this component (avoids hammering, and qBittorrent's ban after failed logins)."""
    st, run = STATUS[name], RUN.cur
    if not CFG["GLUETUN_URL" if name == "gluetun" else "QBIT_URL"]:
        st.update(ok=None, msg="Not configured", at=None)
        run[name] = "off"
        return
    if time.time() < retry_at[name]:
        run[name] = "paused"
        return
    try:
        ok, msg = fn(port, dry)
        run[name] = "mismatch" if not ok else "ok" if "(updated from" in msg else "unchanged"
        st.update(ok=ok, msg=msg, at=time.time())
    except Exception as e:
        delay = num("RETRY_DELAY_MINUTES", 60)
        run[name] = "error"
        log(f"ERROR {name}: {redact(str(e))} (pausing {delay / 60:.0f} min)", "error", name,
            text=f"{redact(str(e))} (pausing {delay / 60:.0f} min)")
        retry_at[name] = time.time() + delay
        st.update(ok=False, msg=f"{redact(str(e))}, retrying in {delay / 60:.0f} min", at=time.time())


# ---------- Windscribe logic ----------
def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(s):
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w") as f:
            json.dump(s, f)
    except OSError as e:
        log(f"State not saved: {e}", "error")


def publish(port, internal, exp, state):
    margin = num("RENEW_MARGIN_HOURS", 3600)
    renewed = state.get("renewed")
    if exp:
        renew_at = exp - margin
    elif renewed:
        renew_at = renewed + num("RENEW_EVERY_DAYS", 86400)
    else:
        renew_at = None
    STATUS.update(port=port, internal=internal, expires=exp, renew_at=renew_at,
                  renewed=renewed, last_check=time.time())


def ws_cycle(force, dry):
    """Read the port and renew it if needed. -> (port, seconds until the next Windscribe call)

    force: reason for an unconditional renewal, or "".
    """
    run = RUN.cur
    check, margin = num("CHECK_EVERY_HOURS", 3600), num("RENEW_MARGIN_HOURS", 3600)
    port, internal, exp = parse_info(ws("GET"))
    run.update(read="ok", port=port)
    state = load_state()
    reason = force or ("No active port" if port is None else "")
    due = bool(reason)
    if not due and internal is not None and internal != port:
        log(f"Port not matching ({port} -> {internal}): renewal needed", "warn", "windscribe")
        due, reason = True, "Port not matching"
    if not due:
        if exp:
            due = exp - time.time() < margin
            reason = "Close to expiry"
        else:
            due = time.time() - state.get("renewed", 0) > num("RENEW_EVERY_DAYS", 86400)
            reason = "Scheduled renewal"
    if due and dry:
        log("Renewal needed (check mode: nothing changed)", "warn", "windscribe")
    elif due:
        run.update(kind="renew", reason=reason, old=port)
        log("Renewing port...", src="windscribe")
        if port:
            ws("DELETE", {"id": port})
            run["delete"] = "ok"
            time.sleep(3)
        ws("POST")  # body without "port" = matching port
        time.sleep(3)
        port, internal, exp = parse_info(ws("GET"))
        if not port:
            raise RuntimeError("No port in the response (see the log above)")
        if internal is not None and internal != port:
            raise RuntimeError(f"The new port is not matching ({port} -> {internal})")
        run.update(create="ok", port=port)
        state["renewed"] = time.time()
        save_state(state)
    publish(port, internal, exp, state)
    log(f"Active port: {port}" + (f", expires in {(exp - time.time()) / 3600:.1f} h" if exp else ""),
        "ok" if port else "warn", "windscribe")
    if exp and not dry:
        return port, min(check, max(600, exp - margin - time.time()))
    return port, check


# ---------- web UI ----------
def public_config():
    with CFG_LOCK:
        out = []
        for key, kind, default, group, label, hint in FIELDS:
            item = {"key": key, "kind": kind, "group": group, "label": label, "hint": hint,
                    "source": SOURCE.get(key)}
            if kind == "secret":
                item["set"] = bool(CFG.get(key))  # never sent back to the browser
            else:
                item["value"] = CFG.get(key)
            if key in CHOICES:
                item["choices"] = CHOICES[key]
            out.append(item)
        return {"fields": out}


def public_status():
    return {**STATUS, "now": time.time(), "mode": CFG["MODE"], "configured": bool(CFG["WS_AUTH_HASH"]),
            "auth": bool(WEBUI_PASSWORD), "log": list(LOGS)[-100:]}


# ---------- login sessions ----------
# Only a hash of each token is stored, salted with the password: changing
# WEBUI_PASSWORD logs everyone out. Sessions survive container restarts.
SESSION_COOKIE = "wpr_session"
SESSION_TTL = 30 * 86400
SESSIONS_PATH = os.path.join(os.path.dirname(STATE) or ".", "sessions.json")
SESSIONS = {}
SESS_LOCK = threading.Lock()
FAILS = {}  # client ip -> [failed attempts, locked until]
MAX_FAILS, LOCKOUT = 5, 300


def sess_digest(token):
    return hashlib.sha256(f"{WEBUI_PASSWORD}:{token}".encode()).hexdigest()


def load_sessions():
    try:
        with open(SESSIONS_PATH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    now = time.time()
    SESSIONS.update({k: v for k, v in data.items() if isinstance(v, (int, float)) and v > now})


def save_sessions():
    try:
        os.makedirs(os.path.dirname(SESSIONS_PATH) or ".", exist_ok=True)
        tmp = SESSIONS_PATH + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(SESSIONS, f)
        os.replace(tmp, SESSIONS_PATH)
    except OSError as e:
        log(f"Sessions not saved: {e}", "error", "webui")


def new_session():
    token = secrets.token_urlsafe(32)
    now = time.time()
    with SESS_LOCK:
        for k in [k for k, v in SESSIONS.items() if v <= now]:
            del SESSIONS[k]
        SESSIONS[sess_digest(token)] = now + SESSION_TTL
        save_sessions()
    return token


def drop_session(token):
    with SESS_LOCK:
        if SESSIONS.pop(sess_digest(token), None):
            save_sessions()


class Handler(BaseHTTPRequestHandler):
    server_version = "windscribe-port-renew"

    def log_message(self, *_):
        pass

    def token(self):
        try:
            c = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return None
        return c[SESSION_COOKIE].value if SESSION_COOKIE in c else None

    def logged_in(self):
        if not WEBUI_PASSWORD:
            return True
        tok = self.token()
        return bool(tok) and SESSIONS.get(sess_digest(tok), 0) > time.time()

    def cookie(self, value, max_age):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
        return f"{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

    def reply(self, code, payload, ctype="application/json", headers=None):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to):
        self.reply(303, b"", "text/plain", {"Location": to})

    def page(self, name):
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            self.reply(200, f.read(), "text/html; charset=utf-8")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/login":
            return self.redirect("/") if self.logged_in() else self.page("login.html")
        if not self.logged_in():
            if path.startswith("/api/"):
                return self.reply(401, {"error": "login required"})
            return self.redirect("/login")
        if path in ("/", "/index.html"):
            self.page("index.html")
        elif path == "/api/status":
            self.reply(200, public_status())
        elif path == "/api/config":
            self.reply(200, public_config())
        else:
            self.reply(404, {"error": "not found"})

    def login(self, body):
        if not WEBUI_PASSWORD:
            return self.reply(200, {"ok": True})
        ip = self.client_address[0]
        count, until = FAILS.get(ip, [0, 0.0])
        if until > time.time():
            mins = max(1, round((until - time.time()) / 60))
            return self.reply(429, {"error": f"Too many attempts. Try again in {mins} min."})
        pw = body.get("password") if isinstance(body, dict) else None
        if isinstance(pw, str) and hmac.compare_digest(pw.encode(), WEBUI_PASSWORD.encode()):
            FAILS.pop(ip, None)
            log(f"Web UI: login from {ip}", ui=False)
            return self.reply(200, {"ok": True}, headers={"Set-Cookie": self.cookie(new_session(), SESSION_TTL)})
        time.sleep(1)
        count += 1
        if count >= MAX_FAILS:
            FAILS[ip] = [0, time.time() + LOCKOUT]
            log(f"Web UI: {MAX_FAILS} failed logins from {ip}, locked for {LOCKOUT // 60} min", "warn", "webui",
                text=f"{MAX_FAILS} failed logins from {ip}, locked for {LOCKOUT // 60} min")
            return self.reply(429, {"error": f"Too many attempts. Try again in {LOCKOUT // 60} min."})
        FAILS[ip] = [count, 0.0]
        self.reply(401, {"error": "Wrong password"})

    def do_POST(self):
        # JSON required: another site cannot send this kind of request without a CORS preflight.
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self.reply(415, {"error": "expected application/json"})
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 65536)
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.reply(400, {"error": "invalid JSON"})
        path = self.path.split("?")[0]
        if path == "/api/login":
            return self.login(body)
        if not self.logged_in():
            return self.reply(401, {"error": "login required"})
        if path == "/api/logout":
            tok = self.token()
            if tok:
                drop_session(tok)
            self.reply(200, {"ok": True}, headers={"Set-Cookie": self.cookie("", 0)})
        elif path == "/api/config":
            if not isinstance(body, dict):
                return self.reply(400, {"error": "expected an object"})
            try:
                save_config(body)
            except (ValueError, OSError) as e:
                return self.reply(400, {"error": str(e)})
            log("Settings saved from the web UI", ui=False)
            for k in retry_at:
                retry_at[k] = 0.0
            CHECK_NOW.set()
            WAKE.set()
            self.reply(200, public_config())
        elif path in ("/api/check", "/api/renew"):
            action = path.rsplit("/", 1)[1]
            if not CFG["WS_AUTH_HASH"]:
                return self.reply(409, {"error": "Set the session auth hash first"})
            if action == "renew" and CFG["MODE"] == "check":
                return self.reply(409, {"error": "Read-only mode: switch the mode to loop to renew"})
            wait = LAST_MANUAL[action] + MANUAL_GAP[action] - time.time()
            if wait > 0:
                return self.reply(429, {"error": f"Please wait {int(wait) + 1} s before trying again"})
            LAST_MANUAL[action] = time.time()
            if action == "renew":
                log("Manual renewal requested from the web UI", ui=False)
                STATUS["renewing"] = True
                RENEW_NOW.set()
            CHECK_NOW.set()
            WAKE.set()
            self.reply(202, {"ok": True})
        else:
            self.reply(404, {"error": "not found"})


def start_webui():
    load_sessions()
    srv = ThreadingHTTPServer(("0.0.0.0", WEBUI_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"Web UI on port {WEBUI_PORT}" + ("" if WEBUI_PASSWORD else " (no password: setting WEBUI_PASSWORD is recommended)"),
        "ok" if WEBUI_PASSWORD else "warn", "webui", title="Startup",
        text=f"Web UI on port {WEBUI_PORT}" if WEBUI_PASSWORD else "No password set")


# ---------- main loop ----------
def main():
    load_config()
    if WEBUI_PORT:
        start_webui()
    elif not CFG["WS_AUTH_HASH"]:
        sys.exit("WS_AUTH_HASH is missing")
    port, next_ws, first = None, 0.0, True
    while True:
        WAKE.clear()
        dry = CFG["MODE"] == "check"
        run = new_run("sync")
        if not CFG["WS_AUTH_HASH"]:
            STATUS["windscribe"].update(ok=False, msg="Session auth hash not set", at=None)
        elif time.time() >= next_ws or CHECK_NOW.is_set():
            CHECK_NOW.clear()
            run["kind"] = "check"
            manual = RENEW_NOW.is_set() and not dry
            RENEW_NOW.clear()
            if manual:
                for k in retry_at:  # push the new port right away
                    retry_at[k] = 0.0
            try:
                force = "Manual request" if manual else "FORCE_RENEW" if FORCE and first and not dry else ""
                port, wait = ws_cycle(force, dry)
                next_ws = time.time() + wait
                STATUS["windscribe"].update(ok=port is not None,
                                            msg="OK" if port else "No port in response", at=time.time())
            except Exception as e:
                delay = num("RETRY_DELAY_MINUTES", 60)
                failed = ("read" if run["kind"] == "check" else
                          "delete" if run["old"] and not run["delete"] else "create")
                run[failed] = "error"
                log(f"ERROR Windscribe: {redact(str(e))} (retrying in {delay / 60:.0f} min)", "error", "windscribe",
                    text=f"{redact(str(e))} (retrying in {delay / 60:.0f} min)")
                next_ws = time.time() + delay
                STATUS["windscribe"].update(ok=False, msg=redact(str(e)), at=time.time())
            STATUS["next_check"] = next_ws
            STATUS["renewing"] = False
            first = False
        if port:  # idempotent: also fixes things after a Gluetun or qBittorrent restart
            guarded("gluetun", ensure_gluetun, port, dry)
            guarded("qbit", ensure_qbit, port, dry)
        run["done"] = True
        if CFG["MODE"] == "once" or (dry and not WEBUI_PORT):
            break
        poll = num("LOCAL_POLL_SECONDS")
        if CFG["WS_AUTH_HASH"]:
            poll = min(poll, next_ws - time.time())
        WAKE.wait(max(1, poll))


if __name__ == "__main__":
    main()
