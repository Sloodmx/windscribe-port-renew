#!/usr/bin/env python3
"""Renouvelle le port éphémère Windscribe (port « matching »: externe = interne),
puis garde Gluetun et qBittorrent synchronisés sur ce port.

- Windscribe: GET / DELETE / POST sur https://api.windscribe.com/EphPortForwarding
  (requêtes relevées dans le navigateur; le format de la RÉPONSE est lu par heuristique).
- Gluetun: PUT /v1/portforward {"ports": [N]} (documenté dans le wiki du control server).
- qBittorrent: API WebUI v2 (listen_port).
- Interface web optionnelle (WEBUI_PORT): état du port + réglages.

Stdlib seulement: tourne dans python:3-alpine sans rien installer.
Commence TOUJOURS par MODE=check (lecture seule).
"""
import base64
import collections
import hmac
import http.cookiejar
import json
import os
import re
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
FORCE = os.getenv("FORCE_RENEW", "0") == "1"  # forcer un renouvellement au 1er passage

STATE = os.getenv("STATE_PATH", "/data/state.json")
CONFIG_PATH = os.getenv("CONFIG_PATH", "/data/config.json")  # réglages enregistrés depuis l'interface
WEBUI_PORT = int(os.getenv("WEBUI_PORT", "8787"))  # 0 = interface désactivée
WEBUI_PASSWORD = os.getenv("WEBUI_PASSWORD", "")
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# ---------- réglages ----------
# Ordre de priorité: config.json (interface) > variable d'environnement > défaut.
FIELDS = [
    # clé, type, défaut, groupe, libellé, aide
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
    """Valide puis fusionne dans config.json. Un secret vide = inchangé."""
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


# ---------- état partagé (boucle <-> interface) ----------
LOGS = collections.deque(maxlen=200)
STATUS = {
    "started": time.time(),
    "port": None, "internal": None, "expires": None, "renew_at": None,
    "next_check": None, "last_check": None, "renewed": None,
    "windscribe": {"ok": None, "msg": "Waiting for first check", "at": None},
    "gluetun": {"ok": None, "msg": "", "at": None},
    "qbit": {"ok": None, "msg": "", "at": None},
}
retry_at = {"gluetun": 0.0, "qbit": 0.0}
WAKE = threading.Event()
CHECK_NOW = threading.Event()


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    LOGS.append(line)
    print(line, flush=True)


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
        raise RuntimeError(f"Windscribe {method} HTTP {e.code}: {redact(e.read().decode(errors='replace'))[:300]}")
    log(f"Windscribe {method} -> {redact(txt)[:800]}")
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
            e = time.time() + n  # secondes restantes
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
        return None  # pas plausible pour un port de 7 jours
    return e


def parse_info(j):
    """Heuristique: le format exact de la réponse n'est pas confirmé. -> (externe, interne, expiration)"""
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
        if start is None and key == "start_ts":  # format réel observé: {"data":{"epf":{"ext","int","start_ts"}}}
            try:
                start = float(v)
            except (TypeError, ValueError):
                pass
    if exp is None and start and start > 1e9:
        exp = start + 7 * 86400  # un port éphémère dure 7 jours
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
        raise RuntimeError(f"Gluetun {method} {path} HTTP {e.code}: {e.read().decode(errors='replace')[:200]}")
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
        raise RuntimeError(f"PUT accepté mais GET /v1/portforward renvoie {after} (attendu [{port}])")
    log(f"Gluetun: port forwardé {ports} -> [{port}]")
    if CFG["GLUETUN_RESTART"]:
        gt("PUT", "/v1/vpn/status", {"status": "stopped"})
        time.sleep(3)
        gt("PUT", "/v1/vpn/status", {"status": "running"})
        log("Gluetun: connexion VPN redémarrée")
    return True, f"Forwarding {port} (updated from {ports or 'nothing'})"


# ---------- qBittorrent ----------
def qbit_session():
    url = CFG["QBIT_URL"]
    hdr = {"Referer": url}
    if CFG["QBIT_API_KEY"]:
        # qBittorrent >= 5.2.0: Authorization: Bearer <clé>, pas de login/cookie du tout.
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
        # Anciennes versions: HTTP 200 + corps "Ok.". Versions récentes: HTTP 204, corps vide,
        # succès marqué par le cookie SID (urlopen lève déjà une HTTPError sur 4xx/5xx).
        if body not in (b"", b"Ok.") or not any(c.name.startswith("QBT_SID") for c in cj):
            raise RuntimeError(f"login qBittorrent refusé (HTTP {resp.status}, corps={body[:50]!r})")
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
    log(f"qBittorrent: port d'écoute {cur.get('listen_port')} -> {port}")
    return True, f"Listening on {port} (updated from {cur.get('listen_port')})"


def guarded(name, fn, port, dry):
    """Un échec met ce composant en pause (évite de marteler, et le ban de qBit après des logins ratés)."""
    st = STATUS[name]
    if not CFG["GLUETUN_URL" if name == "gluetun" else "QBIT_URL"]:
        st.update(ok=None, msg="Not configured", at=None)
        return
    if time.time() < retry_at[name]:
        return
    try:
        ok, msg = fn(port, dry)
        st.update(ok=ok, msg=msg, at=time.time())
    except Exception as e:
        delay = num("RETRY_DELAY_MINUTES", 60)
        log(f"ERREUR {name}: {redact(str(e))} (pause {delay / 60:.0f} min)")
        retry_at[name] = time.time() + delay
        st.update(ok=False, msg=f"{redact(str(e))}, retrying in {delay / 60:.0f} min", at=time.time())


# ---------- logique Windscribe ----------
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
        log(f"État non sauvegardé: {e}")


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
    """Lit le port; le renouvelle si nécessaire. -> (port, secondes avant le prochain appel Windscribe)"""
    check, margin = num("CHECK_EVERY_HOURS", 3600), num("RENEW_MARGIN_HOURS", 3600)
    port, internal, exp = parse_info(ws("GET"))
    state = load_state()
    due = force or port is None
    if not due and internal is not None and internal != port:
        log(f"Port non matching ({port} -> {internal}): renouvellement nécessaire")
        due = True
    if not due:
        if exp:
            due = exp - time.time() < margin
        else:
            due = time.time() - state.get("renewed", 0) > num("RENEW_EVERY_DAYS", 86400)
    if due and dry:
        log("Renouvellement nécessaire (mode check: aucune modification)")
    elif due:
        log("Renouvellement du port…")
        if port:
            ws("DELETE", {"id": port})
            time.sleep(3)
        ws("POST")  # corps sans « port » = port matching
        time.sleep(3)
        port, internal, exp = parse_info(ws("GET"))
        if not port:
            raise RuntimeError("Port introuvable dans la réponse (voir les logs ci-dessus)")
        if internal is not None and internal != port:
            raise RuntimeError(f"Le nouveau port n'est pas matching ({port} -> {internal})")
        state["renewed"] = time.time()
        save_state(state)
    publish(port, internal, exp, state)
    log(f"Port actif: {port}" + (f", expire dans {(exp - time.time()) / 3600:.1f} h" if exp else ""))
    if exp and not dry:
        return port, min(check, max(600, exp - margin - time.time()))
    return port, check


# ---------- interface web ----------
def public_config():
    with CFG_LOCK:
        out = []
        for key, kind, default, group, label, hint in FIELDS:
            item = {"key": key, "kind": kind, "group": group, "label": label, "hint": hint,
                    "source": SOURCE.get(key)}
            if kind == "secret":
                item["set"] = bool(CFG.get(key))  # jamais renvoyé au navigateur
            else:
                item["value"] = CFG.get(key)
            if key in CHOICES:
                item["choices"] = CHOICES[key]
            out.append(item)
        return {"fields": out}


def public_status():
    return {**STATUS, "now": time.time(), "mode": CFG["MODE"], "configured": bool(CFG["WS_AUTH_HASH"]),
            "log": list(LOGS)[-60:]}


class Handler(BaseHTTPRequestHandler):
    server_version = "windscribe-port-renew"

    def log_message(self, *_):
        pass

    def authorized(self):
        if not WEBUI_PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                pw = base64.b64decode(h[6:]).decode().split(":", 1)[1]
                if hmac.compare_digest(pw, WEBUI_PASSWORD):
                    return True
            except (ValueError, IndexError):
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="windscribe-port-renew"')
        self.end_headers()
        return False

    def reply(self, code, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.authorized():
            return
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                self.reply(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/status":
            self.reply(200, public_status())
        elif path == "/api/config":
            self.reply(200, public_config())
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        if not self.authorized():
            return
        # JSON obligatoire: un autre site ne peut pas envoyer ce type de requête sans preflight CORS.
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self.reply(415, {"error": "expected application/json"})
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 65536)
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.reply(400, {"error": "invalid JSON"})
        path = self.path.split("?")[0]
        if path == "/api/config":
            if not isinstance(body, dict):
                return self.reply(400, {"error": "expected an object"})
            try:
                save_config(body)
            except (ValueError, OSError) as e:
                return self.reply(400, {"error": str(e)})
            log("Réglages enregistrés depuis l'interface")
            for k in retry_at:
                retry_at[k] = 0.0
            CHECK_NOW.set()
            WAKE.set()
            self.reply(200, public_config())
        elif path == "/api/check":
            CHECK_NOW.set()
            WAKE.set()
            self.reply(202, {"ok": True})
        else:
            self.reply(404, {"error": "not found"})


def start_webui():
    srv = ThreadingHTTPServer(("0.0.0.0", WEBUI_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"Interface web sur le port {WEBUI_PORT}" + ("" if WEBUI_PASSWORD else " (sans mot de passe: WEBUI_PASSWORD recommandé)"))


# ---------- boucle ----------
def main():
    load_config()
    if WEBUI_PORT:
        start_webui()
    elif not CFG["WS_AUTH_HASH"]:
        sys.exit("WS_AUTH_HASH manquant")
    port, next_ws, first = None, 0.0, True
    while True:
        WAKE.clear()
        dry = CFG["MODE"] == "check"
        if not CFG["WS_AUTH_HASH"]:
            STATUS["windscribe"].update(ok=False, msg="Session auth hash not set", at=None)
        elif time.time() >= next_ws or CHECK_NOW.is_set():
            CHECK_NOW.clear()
            try:
                port, wait = ws_cycle(FORCE and first and not dry, dry)
                next_ws = time.time() + wait
                STATUS["windscribe"].update(ok=port is not None,
                                            msg="OK" if port else "No port in response", at=time.time())
            except Exception as e:
                delay = num("RETRY_DELAY_MINUTES", 60)
                log(f"ERREUR Windscribe: {redact(str(e))} (nouvel essai dans {delay / 60:.0f} min)")
                next_ws = time.time() + delay
                STATUS["windscribe"].update(ok=False, msg=redact(str(e)), at=time.time())
            STATUS["next_check"] = next_ws
            first = False
        if port:  # idempotent: corrige aussi après un redémarrage de Gluetun ou de qBit
            guarded("gluetun", ensure_gluetun, port, dry)
            guarded("qbit", ensure_qbit, port, dry)
        if CFG["MODE"] == "once" or (dry and not WEBUI_PORT):
            break
        poll = num("LOCAL_POLL_SECONDS")
        if CFG["WS_AUTH_HASH"]:
            poll = min(poll, next_ws - time.time())
        WAKE.wait(max(1, poll))


if __name__ == "__main__":
    main()
