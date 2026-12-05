"""Kontroll-Slot (Lease + Warteschlange), RUA-API-Proxy und App-Runner fuer das Jetson-Gateway.

Nur Python-Standardbibliothek.
- Ganze 3-Arm-Zelle wird standardmaessig exklusiv uebernommen (Slot mit TTL + Heartbeat).
- Wartende Teammitglieder kommen in eine FIFO-Warteschlange und koennen waehrenddessen
  Kamerabilder und Status (read-only) weiter abrufen.
- Not-Aus (/api/cell/stop) funktioniert JEDERZEIT fuer alle authentifizierten Nutzer.
"""
import asyncio
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
UI_DIR = HERE / "cell"
APPS_DIR = ROOT / "apps"
LOGS_DIR = ROOT / "logs"

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = int(os.environ.get("RUA_BRIDGE_PORT", "8040"))
DEFAULT_TTL = int(os.environ.get("SLOT_TTL_SECONDS", "600"))
MAX_TTL = 3600
QUEUE_GRACE_SECONDS = 30

# Diese Methoden veraendern nichts an den Armen und duerfen immer gelesen werden
READ_ONLY_METHODS = {
    "describe", "objects", "observe", "camera", "rgb", "depth", "height_map",
    "annotate", "preview", "who_reaches", "reach_map", "handover", "ik", "view_state",
}


class SlotManager:
    def __init__(self):
        self.holder = None      # {token, owner, app, scope, acquired_at, expires_at}
        self.queue = []         # [{ticket_id, owner, app, queued_at}]
        self._reserved = None   # {ticket_id, owner, until} - 30s Vorrecht fuer Listenplatz 1
        self._app_proc = None
        self._app_meta = None

    def _cleanup(self):
        now = time.time()
        if self.holder and now >= self.holder["expires_at"]:
            self.holder = None
            self._promote_next(now)
        if self._reserved and now >= self._reserved["until"]:
            self._reserved = None
            if not self.holder:
                self._promote_next(now)
        if self._app_proc and self._app_proc.poll() is not None:
            if self._app_meta:
                self._app_meta["running"] = False
                self._app_meta["returncode"] = self._app_proc.returncode
            self._app_proc = None

    def _promote_next(self, now):
        if self.queue:
            nxt = self.queue[0]
            self._reserved = {
                "ticket_id": nxt["ticket_id"],
                "owner": nxt["owner"],
                "until": now + QUEUE_GRACE_SECONDS,
            }
        else:
            self._reserved = None

    def status(self):
        self._cleanup()
        now = time.time()
        holder_pub = None
        if self.holder:
            holder_pub = {
                "owner": self.holder["owner"],
                "app": self.holder["app"],
                "scope": self.holder["scope"],
                "acquired_at": self.holder["acquired_at"],
                "expires_at": self.holder["expires_at"],
                "remaining_s": max(0, int(self.holder["expires_at"] - now)),
            }
        q_pub = [
            {
                "position": i + 1,
                "ticket_id": q["ticket_id"],
                "owner": q["owner"],
                "app": q["app"],
                "waiting_s": max(0, int(now - q["queued_at"])),
            }
            for i, q in enumerate(self.queue)
        ]
        return {
            "free": holder_pub is None,
            "holder": holder_pub,
            "queue": q_pub,
            "reserved_for": self._reserved["owner"] if self._reserved else None,
            "running_app": self._app_meta,
        }

    def claim(self, owner, app="manual", ttl_s=DEFAULT_TTL, ticket_id=None, wait=True, scope="cell"):
        self._cleanup()
        now = time.time()
        ttl = max(30, min(int(ttl_s or DEFAULT_TTL), MAX_TTL))
        owner = (owner or "Unbekannt").strip()[:64]
        app = (app or "manual").strip()[:64]

        # Wenn der Slot frei ist: pruefen ob jemand an Platz 1 Vorrecht hat
        if self.holder is None:
            if self._reserved and not (
                (ticket_id and ticket_id == self._reserved["ticket_id"])
                or (owner == self._reserved["owner"])
            ):
                # Jemand anderes hat gerade 30s Vorrecht
                pass
            else:
                # Aus Queue entfernen falls enthalten
                self.queue = [q for q in self.queue if q["ticket_id"] != ticket_id and q["owner"] != owner]
                self._reserved = None
                token = secrets.token_hex(16)
                self.holder = {
                    "token": token,
                    "owner": owner,
                    "app": app,
                    "scope": scope,
                    "acquired_at": now,
                    "expires_at": now + ttl,
                }
                return {"granted": True, "token": token, "lease": self.status()["holder"]}

        if not wait:
            return {"granted": False, "queued": False, "status": self.status()}

        # Schon in der Queue?
        for i, q in enumerate(self.queue):
            if (ticket_id and q["ticket_id"] == ticket_id) or (q["owner"] == owner and q["app"] == app):
                return {
                    "granted": False,
                    "queued": True,
                    "ticket_id": q["ticket_id"],
                    "position": i + 1,
                    "holder": self.status()["holder"],
                }

        tid = secrets.token_hex(8)
        self.queue.append({"ticket_id": tid, "owner": owner, "app": app, "queued_at": now})
        return {
            "granted": False,
            "queued": True,
            "ticket_id": tid,
            "position": len(self.queue),
            "holder": self.status()["holder"],
        }

    def leave_queue(self, ticket_id):
        self._cleanup()
        before = len(self.queue)
        self.queue = [q for q in self.queue if q["ticket_id"] != ticket_id]
        if self._reserved and self._reserved["ticket_id"] == ticket_id:
            self._promote_next(time.time())
        return {"removed": len(self.queue) < before}

    def heartbeat(self, token, ttl_s=DEFAULT_TTL):
        self._cleanup()
        if not self.holder or not token or not secrets.compare_digest(self.holder["token"], token):
            return {"ok": False, "error": "Ungueltiger oder abgelaufener Kontroll-Token"}
        ttl = max(30, min(int(ttl_s or DEFAULT_TTL), MAX_TTL))
        self.holder["expires_at"] = time.time() + ttl
        return {"ok": True, "lease": self.status()["holder"]}

    def release(self, token=None, force=False):
        self._cleanup()
        if not self.holder:
            return {"ok": True, "released": False}
        if not force:
            if not token or not secrets.compare_digest(self.holder["token"], token):
                return {"ok": False, "error": "Nur der aktuelle Halter kann den Slot freigeben (oder force=true)"}
        self.holder = None
        self._promote_next(time.time())
        return {"ok": True, "released": True, "status": self.status()}

    def check_token(self, token):
        self._cleanup()
        if not self.holder:
            return False, "Kein Kontroll-Slot aktiv. Bitte zuerst Kontrolle uebernehmen (/api/cell/claim)."
        if not token or not secrets.compare_digest(self.holder["token"], token):
            return False, f"Zelle ist aktuell gesperrt von '{self.holder['owner']}' ({self.holder['app']})."
        return True, None

    # --- Jetson-Apps (apps/registry.json + apps/*.py) ---
    def _load_registry(self):
        APPS_DIR.mkdir(parents=True, exist_ok=True)
        reg_file = APPS_DIR / "registry.json"
        data = {"apps": {}}
        if reg_file.exists():
            try:
                data = json.loads(reg_file.read_text(encoding="utf-8"))
            except Exception:
                data = {"apps": {}}
        if "apps" not in data or not isinstance(data["apps"], dict):
            data["apps"] = {}
        return data

    def _save_registry(self, data):
        APPS_DIR.mkdir(parents=True, exist_ok=True)
        (APPS_DIR / "registry.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def list_apps(self):
        self._cleanup()
        reg = self._load_registry()["apps"]
        items = []
        seen_py = set()
        for app_id, meta in sorted(reg.items()):
            items.append({
                "id": app_id,
                "title": meta.get("title") or app_id,
                "description": meta.get("description") or "",
                "workdir": meta.get("workdir") or ".",
                "command": meta.get("command") or "",
                "git_url": meta.get("git_url") or "",
                "branch": meta.get("branch") or "main",
                "builtin": bool(meta.get("builtin")),
            })
            cmd = meta.get("command") or ""
            for p in APPS_DIR.glob("*.py"):
                if p.name in cmd:
                    seen_py.add(p.name)
        for p in sorted(APPS_DIR.glob("*.py")):
            if p.name.startswith("_") or p.name in seen_py:
                continue
            items.append({
                "id": p.name,
                "title": p.name,
                "description": "Lokales Python-Skript in apps/",
                "workdir": ".",
                "command": f"python3 -u apps/{p.name}",
                "git_url": "",
                "branch": "",
                "builtin": False,
            })
        log_tail = ""
        log_file = LOGS_DIR / "app.log"
        if log_file.exists():
            try:
                log_tail = "\n".join(log_file.read_text(errors="replace").splitlines()[-40:])
            except OSError:
                pass
        return {"apps": items, "running": self._app_meta, "log_tail": log_tail}

    def deploy_app(self, app_id, title="", git_url="", branch="main", command="", description=""):
        clean = "".join(c for c in (app_id or "").strip().lower() if c.isalnum() or c in "-_")[:40]
        if not clean:
            return False, "App-ID darf nur Buchstaben, Ziffern, '-' und '_' enthalten."
        branch = (branch or "main").strip()
        git_url = (git_url or "").strip()
        command = (command or "").strip()
        if not command:
            return False, "Bitte einen Start-Befehl angeben (z. B. 'python3 main.py' oder 'pixi run kernel')."

        reg = self._load_registry()
        existing = reg["apps"].get(clean)
        if existing and existing.get("workdir") == "vendor/rua":
            target_dir = ROOT / "vendor" / "rua"
            workdir = "vendor/rua"
        else:
            target_dir = APPS_DIR / clean
            workdir = f"apps/{clean}" if git_url else "."

        out_log = ""
        if git_url:
            try:
                if (target_dir / ".git").exists():
                    cp = subprocess.run(
                        ["git", "-C", str(target_dir), "pull", "--ff-only", "origin", branch],
                        capture_output=True, text=True, timeout=180,
                    )
                else:
                    target_dir.parent.mkdir(parents=True, exist_ok=True)
                    cp = subprocess.run(
                        ["git", "clone", "--recurse-submodules", "-b", branch, git_url, str(target_dir)],
                        capture_output=True, text=True, timeout=300,
                    )
                out_log = (cp.stdout + "\n" + cp.stderr).strip()
                if cp.returncode != 0:
                    return False, f"Git-Fehler:\n{out_log[-800:]}"
            except Exception as e:
                return False, f"Deploy fehlgeschlagen: {e}"

        reg["apps"][clean] = {
            "title": (title or clean).strip()[:80],
            "description": (description or "").strip()[:200],
            "workdir": workdir,
            "command": command,
            "git_url": git_url,
            "branch": branch,
            "builtin": bool(existing and existing.get("builtin")),
        }
        self._save_registry(reg)
        return True, {"id": clean, "entry": reg["apps"][clean], "output": out_log[-800:]}

    def delete_app(self, app_id):
        reg = self._load_registry()
        entry = reg["apps"].get(app_id)
        if not entry:
            return False, f"App '{app_id}' nicht in registry.json gefunden."
        if entry.get("builtin"):
            return False, f"App '{app_id}' ist eingebaut und kann nicht geloescht werden."
        del reg["apps"][app_id]
        self._save_registry(reg)
        return True, {"deleted": app_id}

    def start_app(self, name, owner="Jetson-App", token=None, gateway_port=8889):
        self._cleanup()
        if self._app_proc and self._app_proc.poll() is None:
            return False, f"Es laeuft bereits eine App ({self._app_meta['name']}). Bitte zuerst stoppen."

        reg = self._load_registry()["apps"]
        if name in reg:
            entry = reg[name]
            workdir = (ROOT / entry.get("workdir", ".")).resolve()
            command = entry.get("command", "").strip()
            if not workdir.exists():
                return False, f"Arbeitsverzeichnis '{entry.get('workdir')}' existiert nicht. Erst Setup/Deploy ausfuehren."
            app_label = name
            popen_cmd = ["/bin/bash", "-lc", command]
        else:
            safe = Path(name).name
            target = APPS_DIR / safe
            if not safe.endswith(".py") or not target.is_file():
                return False, f"App '{name}' nicht gefunden."
            workdir = ROOT
            app_label = safe
            popen_cmd = [sys.executable, "-u", str(target)]

        # Slot-Token verwenden oder neu claimen
        use_token = token
        if not use_token:
            res = self.claim(owner=owner, app=app_label, wait=False)
            if not res.get("granted"):
                return False, "Zelle ist aktuell durch jemand anderen belegt."
            use_token = res["token"]
        else:
            ok, err = self.check_token(use_token)
            if not ok:
                return False, err

        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_fh = open(LOGS_DIR / "app.log", "wb")
        env = os.environ.copy()
        home = os.path.expanduser("~")
        env["PATH"] = f"{home}/.pixi/bin:{home}/.local/bin:{home}/.cargo/bin:" + env.get("PATH", "")
        env["RBF_URL"] = f"http://127.0.0.1:{gateway_port}"
        env["RBF_TOKEN"] = use_token
        env["RBF_OWNER"] = owner
        env["PYTHONPATH"] = str(ROOT / "client") + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        self._app_proc = subprocess.Popen(
            popen_cmd,
            cwd=str(workdir),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._app_meta = {
            "name": app_label,
            "owner": owner,
            "pid": self._app_proc.pid,
            "started_at": time.time(),
            "running": True,
            "returncode": None,
        }
        return True, self._app_meta

    def stop_app(self):
        self._cleanup()
        if not self._app_proc or self._app_proc.poll() is not None:
            return {"stopped": False}
        try:
            os.killpg(os.getpgid(self._app_proc.pid), signal.SIGTERM)
        except Exception:
            try:
                self._app_proc.terminate()
            except Exception:
                pass
        if self._app_meta:
            self._app_meta["running"] = False
        return {"stopped": True, "name": self._app_meta["name"] if self._app_meta else None}


SLOTS = SlotManager()


async def _read_body(reader, headers, get_header, limit=4 * 1024 * 1024):
    ln = int(get_header(headers, "Content-Length") or 0)
    if ln <= 0:
        return b""
    return await reader.readexactly(min(ln, limit))


async def _bridge_request(method, target, body=b"", ctype="application/json"):
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(BRIDGE_HOST, BRIDGE_PORT), 3)
    except Exception as e:
        return 503, "application/json", json.dumps({"ok": False, "error": f"RUA-Bridge nicht erreichbar ({e})"}).encode()
    try:
        req = (
            f"{method} {target} HTTP/1.1\r\n"
            f"Host: {BRIDGE_HOST}:{BRIDGE_PORT}\r\n"
            f"Content-Type: {ctype}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1") + body
        w.write(req)
        await w.drain()
        raw = await asyncio.wait_for(r.read(), 120)
    finally:
        try:
            w.close()
        except Exception:
            pass
    head, _, payload = raw.partition(b"\r\n\r\n")
    first = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    parts = first.split(" ", 2)
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 502
    resp_ctype = "application/json"
    for line in head.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-type:"):
            resp_ctype = line.split(b":", 1)[1].decode("latin-1").strip()
            break
    return status, resp_ctype, payload


def _is_read_only(method_name):
    _, _, fn = method_name.rpartition(".")
    return fn in READ_ONLY_METHODS


async def _json_resp(writer, respond, code_text, data):
    return await respond(writer, code_text, json.dumps(data, ensure_ascii=False), "application/json; charset=utf-8")


async def handle(path, target, method, headers, reader, writer, respond, get_header, gateway_port=8889):
    # Web-UI unter /cell/
    if path == "/cell":
        return await respond(writer, "301 Moved Permanently", extra=[("Location", "/cell/")])
    if path == "/cell/" or path == "/cell/index.html":
        html_file = UI_DIR / "index.html"
        if not html_file.exists():
            return await respond(writer, "404 Not Found", "cell/index.html fehlt")
        return await respond(writer, "200 OK", html_file.read_bytes(), "text/html; charset=utf-8")

    # API unter /api/cell/...
    if path == "/api/cell/status" and method == "GET":
        b_code, _, b_body = await _bridge_request("GET", "/health")
        try:
            bridge = json.loads(b_body.decode("utf-8"))
        except Exception:
            bridge = {"ok": False, "connected": False}
        data = SLOTS.status()
        data["bridge"] = bridge
        data["bridge_http"] = b_code
        return await _json_resp(writer, respond, "200 OK", data)

    if path == "/api/cell/claim" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        req = json.loads(raw.decode("utf-8") or "{}")
        res = SLOTS.claim(
            owner=req.get("owner", "Team"),
            app=req.get("app", "manual"),
            ttl_s=req.get("ttl_s", DEFAULT_TTL),
            ticket_id=req.get("ticket_id"),
            wait=req.get("wait", True),
            scope=req.get("scope", "cell"),
        )
        code = "200 OK" if res.get("granted") else "202 Accepted"
        return await _json_resp(writer, respond, code, res)

    if path == "/api/cell/queue/leave" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        req = json.loads(raw.decode("utf-8") or "{}")
        return await _json_resp(writer, respond, "200 OK", SLOTS.leave_queue(req.get("ticket_id", "")))

    if path == "/api/cell/heartbeat" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        req = json.loads(raw.decode("utf-8") or "{}")
        token = req.get("token") or get_header(headers, "X-Cell-Token")
        res = SLOTS.heartbeat(token, req.get("ttl_s", DEFAULT_TTL))
        return await _json_resp(writer, respond, "200 OK" if res.get("ok") else "409 Conflict", res)

    if path == "/api/cell/release" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        req = json.loads(raw.decode("utf-8") or "{}")
        token = req.get("token") or get_header(headers, "X-Cell-Token")
        res = SLOTS.release(token=token, force=bool(req.get("force")))
        return await _json_resp(writer, respond, "200 OK" if res.get("ok") else "403 Forbidden", res)

    if path == "/api/cell/stop" and method == "POST":
        # NOT-AUS: immer fuer alle erlaubt, ohne Slot!
        SLOTS.stop_app()
        code, ctype, payload = await _bridge_request("POST", "/stop", b"{}")
        return await respond(writer, f"{code} {'OK' if code == 200 else 'Error'}", payload, ctype)

    if path.startswith("/api/cell/image/") and method == "GET":
        # Schneller Bild-Proxy (read-only)
        sub = target[len("/api/cell"):]  # -> /image/<arm>/<cam>.jpg?...
        code, ctype, payload = await _bridge_request("GET", sub)
        return await respond(writer, f"{code} {'OK' if code == 200 else 'Error'}", payload, ctype)

    if path == "/api/cell/call" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        try:
            req = json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:
            return await _json_resp(writer, respond, "400 Bad Request", {"ok": False, "error": str(e)})
        mname = req.get("method", "")
        if not mname:
            return await _json_resp(writer, respond, "400 Bad Request", {"ok": False, "error": "Feld 'method' fehlt"})
        if mname != "stop" and not _is_read_only(mname):
            token = get_header(headers, "X-Cell-Token") or req.get("token")
            ok, err = SLOTS.check_token(token)
            if not ok:
                return await _json_resp(writer, respond, "409 Conflict", {
                    "ok": False, "error": err, "slot": SLOTS.status()
                })
        code, ctype, payload = await _bridge_request("POST", "/call", raw)
        return await respond(writer, f"{code} {'OK' if code == 200 else 'Error'}", payload, ctype)

    # Jetson-hosted Apps
    if path == "/api/cell/apps" and method == "GET":
        return await _json_resp(writer, respond, "200 OK", SLOTS.list_apps())

    if path == "/api/cell/apps/start" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        req = json.loads(raw.decode("utf-8") or "{}")
        token = get_header(headers, "X-Cell-Token") or req.get("token")
        ok, res = SLOTS.start_app(
            name=req.get("name", ""),
            owner=req.get("owner", "Jetson-App"),
            token=token,
            gateway_port=gateway_port,
        )
        if not ok:
            return await _json_resp(writer, respond, "409 Conflict", {"ok": False, "error": res})
        return await _json_resp(writer, respond, "200 OK", {"ok": True, "app": res})

    if path == "/api/cell/apps/stop" and method == "POST":
        return await _json_resp(writer, respond, "200 OK", SLOTS.stop_app())

    if path == "/api/cell/apps/deploy" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        req = json.loads(raw.decode("utf-8") or "{}")
        ok, res = await asyncio.to_thread(
            SLOTS.deploy_app,
            req.get("id", ""),
            req.get("title", ""),
            req.get("git_url", ""),
            req.get("branch", "main"),
            req.get("command", ""),
            req.get("description", ""),
        )
        if not ok:
            return await _json_resp(writer, respond, "400 Bad Request", {"ok": False, "error": res})
        return await _json_resp(writer, respond, "200 OK", {"ok": True, "deploy": res})

    if path == "/api/cell/apps/delete" and method == "POST":
        raw = await _read_body(reader, headers, get_header)
        req = json.loads(raw.decode("utf-8") or "{}")
        ok, res = SLOTS.delete_app(req.get("id", ""))
        if not ok:
            return await _json_resp(writer, respond, "400 Bad Request", {"ok": False, "error": res})
        return await _json_resp(writer, respond, "200 OK", {"ok": True, **res})

    return await _json_resp(writer, respond, "404 Not Found", {"error": "Unbekannter Cell-Endpunkt"})
