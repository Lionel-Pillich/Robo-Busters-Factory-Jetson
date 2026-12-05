#!/usr/bin/env python3
"""Passwort-Gateway fuer Station, RealSense, Kalibrierung und IK-API.

Alle Dienste lauschen nur lokal (127.0.0.1). Dieses Gateway ist der einzige Zugang aus dem Netzwerk:

  http://<ip>:8889/studio/       -> Sprachstudio und Aufgabenliste
  http://<ip>:8889/              -> Station (Weboberflaeche + WebSocket /api)   127.0.0.1:18889
  http://<ip>:8889/realsense/    -> RealSense-Dienst                            127.0.0.1:8030
  http://<ip>:8889/kalibrierung/ -> Kalibrier-Oberflaeche                       127.0.0.1:8090
  http://<ip>:8889/ik/           -> IK-API (z. B. /ik/api/v1/arms)              127.0.0.1:8020

Anmeldung im Browser ueber /login (Cookie, 30 Tage). Skripte: HTTP Basic Auth, Benutzername egal,
z. B.  curl -u team:PASSWORT http://<ip>:8889/ik/api/v1/arms
Zugriffe vom Rechner selbst (127.0.0.1) brauchen kein Passwort.

  python gateway.py --set-password      # Passwort setzen/aendern
  python gateway.py                     # starten
Nur Standardbibliothek, Python >= 3.6.
"""
import argparse
import asyncio
import base64
import getpass
import hashlib
import hmac
import html
import json
import os
import secrets
import sys
import time
from urllib.parse import parse_qs, quote, urlsplit

import cell_service
import studio_service

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
COOKIE = "rbf_session"
SESSION_DAYS = 30

ROUTES = [  # (Praefix, Ziel-Host, Ziel-Port, Praefix entfernen)
    ("/realsense/", "127.0.0.1", 8030, True),
    ("/realsense2/", "127.0.0.1", 8031, True),
    ("/kalibrierung/", "127.0.0.1", 8090, True),
    ("/ik/", "127.0.0.1", 8020, True),
    ("/", "127.0.0.1", 18889, False),
]


# ------------------------------------------------------------------ Config ---

def load_config():
    if not os.path.exists(CONFIG):
        return None
    with open(CONFIG) as f:
        return json.load(f)


def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), 200000).hex()
    return salt, h


def set_password(pw):
    cfg = load_config() or {}
    cfg["salt"], cfg["hash"] = hash_password(pw)
    cfg["cookie_key"] = secrets.token_hex(32)   # neues Passwort -> alte Anmeldungen ungueltig
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=2)
    try:
        os.chmod(CONFIG, 0o600)
    except OSError:
        pass


class Auth(object):
    def __init__(self, cfg):
        self.salt, self.hash = cfg["salt"], cfg["hash"]
        self.key = bytes.fromhex(cfg["cookie_key"])
        self.basic_ok = set()

    def check_password(self, pw):
        return hmac.compare_digest(hash_password(pw, self.salt)[1], self.hash)

    def make_cookie(self):
        exp = str(int(time.time()) + SESSION_DAYS * 86400)
        sig = hmac.new(self.key, exp.encode(), hashlib.sha256).hexdigest()
        return "%s.%s" % (exp, sig)

    def check_cookie(self, value):
        try:
            exp, sig = value.split(".", 1)
            good = hmac.new(self.key, exp.encode(), hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig, good) and int(exp) > time.time()
        except Exception:
            return False

    def check_basic(self, header):
        if header in self.basic_ok:
            return True
        try:
            pw = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8").split(":", 1)[1]
        except Exception:
            return False
        if self.check_password(pw):
            self.basic_ok.add(header)
            return True
        return False


# ------------------------------------------------------------------- HTTP ----

LOGIN_PAGE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Robo Busters Anmeldung</title>
<style>
:root{--bg:#f5f6f8;--card:#fff;--text:#1b1f24;--muted:#616a75;--line:#dde1e6;--accent:#16a34a;--err:#b91c1c}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--card:#1a1f25;--text:#e7eaee;--muted:#9aa4af;--line:#2c333b;--err:#f87171}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--text);
font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;padding:16px;box-sizing:border-box}
form{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:24px;width:100%;max-width:340px}
h1{font-size:19px;margin:0 0 4px}p{color:var(--muted);margin:0 0 16px;font-size:14px}
input{width:100%;box-sizing:border-box;font:inherit;padding:10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text)}
button{margin-top:12px;width:100%;font:inherit;font-weight:600;padding:10px;border:0;border-radius:8px;background:var(--accent);color:#fff;cursor:pointer}
.err{color:var(--err);font-size:14px;margin:10px 0 0}</style></head><body>
<form method="post" action="/login"><h1>Robo Busters Factory</h1><p>Roboterarm, Kameras und Kalibrierung</p>
<input type="hidden" name="next" value="{{next}}">
<input type="password" name="password" placeholder="Passwort" autofocus required autocomplete="current-password">
<button type="submit">Anmelden</button>{{error}}</form></body></html>"""


async def read_head(reader):
    data = await reader.readuntil(b"\r\n\r\n")
    if len(data) > 65536:
        raise ValueError("Header zu gross")
    return data


def parse_head(raw):
    lines = raw.decode("latin-1").split("\r\n")
    method, target, version = lines[0].split(" ", 2)
    headers = []
    for line in lines[1:]:
        if line and ":" in line:
            k, v = line.split(":", 1)
            headers.append((k.strip(), v.strip()))
    return method, target, version, headers


def get_header(headers, name):
    name = name.lower()
    for k, v in headers:
        if k.lower() == name:
            return v
    return None


def get_cookie(headers, name):
    for k, v in headers:
        if k.lower() == "cookie":
            for part in v.split(";"):
                if "=" in part:
                    ck, cv = part.strip().split("=", 1)
                    if ck == name:
                        return cv
    return None


async def respond(writer, status, body=b"", ctype="text/html; charset=utf-8", extra=()):
    if isinstance(body, str):
        body = body.encode("utf-8")
    head = "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\nCache-Control: no-store\r\nConnection: close\r\n" % (
        status, ctype, len(body))
    for k, v in extra:
        head += "%s: %s\r\n" % (k, v)
    writer.write(head.encode("latin-1") + b"\r\n" + body)
    await writer.drain()


async def pipe(reader, writer):
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


class Gateway(object):
    def __init__(self, auth, require_auth=False, port=8889):
        self.auth = auth
        self.require_auth = require_auth
        self.port = port
        self.voice_slots = asyncio.Semaphore(4)

    async def handle(self, reader, writer):
        try:
            await self._handle(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        except Exception as e:  # nie den ganzen Dienst sterben lassen
            sys.stderr.write("Fehler: %r\n" % (e,))
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle(self, reader, writer):
        raw = await read_head(reader)
        method, target, version, headers = parse_head(raw)
        path = urlsplit(target).path
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        local = peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        if path == "/login":
            return await self._login(reader, writer, method, target, headers)
        if path == "/logout":
            return await respond(writer, "302 Found", extra=[
                ("Location", "/login"), ("Set-Cookie", "%s=; Path=/; Max-Age=0" % COOKIE)])

        authed = (local and not self.require_auth) or self.auth.check_cookie(get_cookie(headers, COOKIE) or "")
        if not authed:
            basic = get_header(headers, "Authorization")
            authed = bool(basic and basic.lower().startswith("basic ") and self.auth.check_basic(basic))
        if not authed:
            accept = get_header(headers, "Accept") or ""
            if method == "GET" and "text/html" in accept:
                return await respond(writer, "302 Found", extra=[("Location", "/login?next=" + quote(target, safe=""))])
            return await respond(writer, "401 Unauthorized", '{"error": "Anmeldung noetig"}', "application/json")

        if path == "/cell" or path.startswith("/cell/") or path.startswith("/api/cell/"):
            return await cell_service.handle(path, target, method, headers, reader, writer,
                                             respond, get_header, gateway_port=self.port)

        if path == "/studio" or path.startswith("/studio/"):
            return await studio_service.handle(path, method, headers, reader, writer,
                                               respond, get_header, self.voice_slots)

        for prefix, host, port, strip in ROUTES:
            if path + "/" == prefix:          # /kalibrierung -> /kalibrierung/
                return await respond(writer, "301 Moved Permanently", extra=[("Location", prefix)])
            if path.startswith(prefix):
                new_target = target[len(prefix) - 1:] if strip else target
                break

        upgrade = (get_header(headers, "Upgrade") or "").lower() == "websocket"
        out = ["%s %s %s" % (method, new_target, version)]
        for k, v in headers:
            kl = k.lower()
            if kl in ("connection", "keep-alive", "proxy-connection", "authorization"):
                continue
            if kl == "cookie":
                continue  # Gateway-Cookie nicht an die Dienste weitergeben
            out.append("%s: %s" % (k, v))
        out.append("Connection: %s" % ("Upgrade" if upgrade else "close"))
        out.append("X-Forwarded-For: %s" % peer)
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
        except Exception:
            return await respond(writer, "502 Bad Gateway",
                                 "<h1>Dienst nicht erreichbar</h1><p>%s:%d laeuft nicht.</p>" % (host, port))
        up_writer.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
        await up_writer.drain()
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))

    async def _login(self, reader, writer, method, target, headers):
        nxt = parse_qs(urlsplit(target).query).get("next", ["/"])[0]
        error = ""
        if method == "POST":
            ln = int(get_header(headers, "Content-Length") or 0)
            body = (await reader.readexactly(min(ln, 4096))).decode("utf-8", "replace")
            form = parse_qs(body)
            nxt = form.get("next", ["/"])[0]
            if self.auth.check_password(form.get("password", [""])[0]):
                if not nxt.startswith("/") or nxt.startswith("//"):
                    nxt = "/"
                return await respond(writer, "302 Found", extra=[
                    ("Location", nxt),
                    ("Set-Cookie", "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (
                        COOKIE, self.auth.make_cookie(), SESSION_DAYS * 86400))])
            await asyncio.sleep(1.0)  # Raten bremsen
            error = '<p class="err">Falsches Passwort.</p>'
        page = LOGIN_PAGE.replace("{{next}}", html.escape(nxt, quote=True)).replace("{{error}}", error)
        await respond(writer, "200 OK", page)


def main():
    ap = argparse.ArgumentParser(description="Passwort-Gateway")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8889)
    ap.add_argument("--require-auth", action="store_true", help="Auch über Loopback anmelden (HTTPS-Proxy)")
    ap.add_argument("--configure-voice", action="store_true", help="ElevenLabs-Verbindung einrichten")
    ap.add_argument("--set-password", action="store_true")
    ap.add_argument("--password-file", help="Passwort aus Datei lesen (mit --set-password)")
    args = ap.parse_args()

    if args.configure_voice:
        studio_service.configure_voice()
        return

    if args.set_password:
        if args.password_file:
            with open(args.password_file) as f:
                pw = f.read().strip()
        else:
            pw = getpass.getpass("Neues Passwort: ")
            if pw != getpass.getpass("Wiederholen: "):
                sys.exit("Passwoerter stimmen nicht ueberein")
        if len(pw) < 6:
            sys.exit("Passwort zu kurz (mind. 6 Zeichen)")
        set_password(pw)
        print("Passwort gespeichert in %s" % CONFIG)
        return

    cfg = load_config()
    if not cfg:
        sys.exit("Noch kein Passwort gesetzt: python gateway.py --set-password")
    gw = Gateway(Auth(cfg), require_auth=args.require_auth, port=args.port)
    loop = asyncio.get_event_loop()
    server = loop.run_until_complete(asyncio.start_server(gw.handle, args.host, args.port))
    print("Gateway laeuft auf http://%s:%d (Strg+C beendet)" % (args.host, args.port))
    try:
        loop.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()


if __name__ == "__main__":
    main()
