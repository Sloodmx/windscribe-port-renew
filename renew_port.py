#!/usr/bin/env python3
"""Renouvelle le port éphémère Windscribe (port « matching »: externe = interne),
puis garde Gluetun et qBittorrent synchronisés sur ce port.

- Windscribe: GET / DELETE / POST sur https://api.windscribe.com/EphPortForwarding
  (requêtes relevées dans le navigateur; le format de la RÉPONSE est lu par heuristique).
- Gluetun: PUT /v1/portforward {"ports": [N]} (documenté dans le wiki du control server).
- qBittorrent: API WebUI v2 (listen_port).

Stdlib seulement: tourne dans python:3-alpine sans rien installer.
Commence TOUJOURS par MODE=check (lecture seule).
"""
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API = os.getenv("WS_API", "https://api.windscribe.com/EphPortForwarding")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"

HASH = os.getenv("WS_AUTH_HASH", "").strip()
MODE = os.getenv("MODE", "check")  # check | once | loop
FORCE = os.getenv("FORCE_RENEW", "0") == "1"  # forcer un renouvellement au 1er passage
MARGIN = float(os.getenv("RENEW_MARGIN_HOURS", "24")) * 3600
FALLBACK_DAYS = float(os.getenv("RENEW_EVERY_DAYS", "6"))  # si l'expiration est illisible
CHECK = float(os.getenv("CHECK_EVERY_HOURS", "6")) * 3600  # intervalle des appels à Windscribe
POLL = float(os.getenv("LOCAL_POLL_SECONDS", "300"))  # vérifs locales (Gluetun/qBit), sans toucher Windscribe
RETRY = float(os.getenv("RETRY_DELAY_MINUTES", "60")) * 60

QBIT_URL = os.getenv("QBIT_URL", "").rstrip("/")
QBIT_USER = os.getenv("QBIT_USER", "")
QBIT_PASS = os.getenv("QBIT_PASS", "")
QBIT_API_KEY = os.getenv("QBIT_API_KEY", "").strip()  # qBittorrent >= 5.2.0: remplace user/pass
GLUETUN_URL = os.getenv("GLUETUN_URL", "").rstrip("/")
GLUETUN_API_KEY = os.getenv("GLUETUN_API_KEY", "")
GLUETUN_RESTART = os.getenv("GLUETUN_RESTART", "0") == "1"  # redémarrer le VPN après un changement de port

STATE = os.getenv("STATE_PATH", "/data/state.json")
retry_at = {"gluetun": 0.0, "qbit": 0.0}


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def redact(txt):
    if not HASH:
        return txt
    return txt.replace(HASH, "XXX").replace(urllib.parse.quote(HASH, safe=""), "XXX")


# ---------- Windscribe ----------
def ws(method, extra=None):
    body = None
    headers = {
        "Authorization": f"Bearer {HASH}",
        "Origin": "https://windscribe.com",
        "Referer": "https://windscribe.com/",
        "User-Agent": UA,
        "Accept": "*/*",
    }
    if method != "GET":
        body = urllib.parse.urlencode({"session_auth_hash": HASH, **(extra or {})}).encode()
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
    if GLUETUN_API_KEY:
        headers["X-API-Key"] = GLUETUN_API_KEY
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(GLUETUN_URL + path, body, headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            txt = r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Gluetun {method} {path} HTTP {e.code}: {e.read().decode(errors='replace')[:200]}")
    return json.loads(txt) if txt.strip() else {}


def gt_ports():
    cur = gt("GET", "/v1/portforward")
    return cur.get("ports") or ([cur["port"]] if cur.get("port") else [])


def ensure_gluetun(port):
    if not GLUETUN_URL:
        return
    ports = gt_ports()
    if ports == [port]:
        return
    gt("PUT", "/v1/portforward", {"ports": [port]})
    after = gt_ports()
    if after != [port]:
        raise RuntimeError(f"PUT accepté mais GET /v1/portforward renvoie {after} (attendu [{port}])")
    log(f"Gluetun: port forwardé {ports} -> [{port}]")
    if GLUETUN_RESTART:
        gt("PUT", "/v1/vpn/status", {"status": "stopped"})
        time.sleep(3)
        gt("PUT", "/v1/vpn/status", {"status": "running"})
        log("Gluetun: connexion VPN redémarrée")


# ---------- qBittorrent ----------
def ensure_qbit(port):
    if not QBIT_URL:
        return
    hdr = {"Referer": QBIT_URL}
    if QBIT_API_KEY:
        # qBittorrent >= 5.2.0: Authorization: Bearer <clé>, pas de login/cookie du tout.
        hdr["Authorization"] = f"Bearer {QBIT_API_KEY}"
        opener = urllib.request.build_opener()

        def call(req):
            return opener.open(req, timeout=15)
    else:
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        login = urllib.request.Request(
            QBIT_URL + "/api/v2/auth/login",
            urllib.parse.urlencode({"username": QBIT_USER, "password": QBIT_PASS}).encode(),
            hdr,
        )
        resp = opener.open(login, timeout=15)
        body = resp.read().strip()
        # Anciennes versions: HTTP 200 + corps "Ok.". Versions récentes: HTTP 204, corps vide,
        # succès marqué par le cookie SID (resp.status est déjà vérifié par urlopen, qui lève
        # une HTTPError sur 4xx/5xx avant même d'arriver ici).
        if body not in (b"", b"Ok.") or not any(c.name.startswith("QBT_SID") for c in cj):
            raise RuntimeError(f"login qBittorrent refusé (HTTP {resp.status}, corps={body[:50]!r})")

        def call(req):
            return opener.open(req, timeout=15)

    cur = json.loads(call(urllib.request.Request(QBIT_URL + "/api/v2/app/preferences", headers=hdr)).read())
    if cur.get("listen_port") == port and not cur.get("upnp"):
        return
    prefs = {"listen_port": port, "random_port": False, "upnp": False}
    setp = urllib.request.Request(
        QBIT_URL + "/api/v2/app/setPreferences",
        urllib.parse.urlencode({"json": json.dumps(prefs)}).encode(),
        hdr,
    )
    call(setp).read()
    log(f"qBittorrent: port d'écoute {cur.get('listen_port')} -> {port}")


def guarded(name, fn, port):
    """Un échec met ce composant en pause (évite de marteler, et le ban de qBit après des logins ratés)."""
    if time.time() < retry_at[name]:
        return
    try:
        fn(port)
    except Exception as e:
        log(f"ERREUR {name}: {e} (pause {RETRY / 60:.0f} min)")
        retry_at[name] = time.time() + RETRY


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


def ws_cycle(force):
    """Lit le port; le renouvelle si nécessaire. -> (port, secondes avant le prochain appel Windscribe)"""
    port, internal, exp = parse_info(ws("GET"))
    state = load_state()
    due = force or port is None
    if not due and internal is not None and internal != port:
        log(f"Port non matching ({port} -> {internal}): renouvellement nécessaire")
        due = True
    if not due:
        if exp:
            due = exp - time.time() < MARGIN
        else:
            due = time.time() - state.get("renewed", 0) > FALLBACK_DAYS * 86400
    if due:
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
    log(f"Port actif: {port}" + (f", expire dans {(exp - time.time()) / 3600:.1f} h" if exp else ""))
    if exp:
        return port, min(CHECK, max(600, exp - MARGIN - time.time()))
    return port, CHECK


def main():
    if not HASH:
        sys.exit("WS_AUTH_HASH manquant")
    if MODE == "check":  # lecture seule partout
        port, internal, exp = parse_info(ws("GET"))
        log(f"Windscribe: externe={port} interne={internal} expiration={exp}")
        if GLUETUN_URL:
            try:
                log(f"Gluetun: ports forwardés actuels = {gt_ports()}")
            except Exception as e:
                log(f"Gluetun: lecture impossible ({GLUETUN_URL}): {e}")
        return
    port, next_ws, first = None, 0.0, True
    while True:
        if time.time() >= next_ws:
            try:
                port, wait = ws_cycle(FORCE and first)
                next_ws = time.time() + wait
            except Exception as e:
                log(f"ERREUR Windscribe: {e} (nouvel essai dans {RETRY / 60:.0f} min)")
                next_ws = time.time() + RETRY
            first = False
        if port:  # idempotent: corrige aussi après un redémarrage de Gluetun ou de qBit
            guarded("gluetun", ensure_gluetun, port)
            guarded("qbit", ensure_qbit, port)
        if MODE == "once":
            break
        time.sleep(POLL)


if __name__ == "__main__":
    main()