"""Leichtgewichtiger Python-Client fuer die Robo-Busters-Zelle auf dem Jetson.

Keine externen Pakete noetig (nur Python-Standardbibliothek).
Waehlt automatisch die schnellste Verbindung:
  1. USB-C Fast Connection:  http://192.168.55.1:8889  (< 1 ms Latenz, direkt per USB-C-Kabel)
  2. Team-Netzwerk/Tailscale: http://100.124.91.56:8889 (oder RBF_URL)

Beispiel (auf jedem Laptop oder direkt auf dem Jetson):
    from rbf_client import CellClient

    with CellClient(password="DEIN_PASSWORT", owner="Lionel", app="demo") as cell:
        print(cell.describe())
        print(cell.orange.observe()["tcp"])
        jpg = cell.orange.rgb_jpeg("scene", annotate=True)
        plan = cell.orange.plan_named("ready", speed=0.15)
        cell.orange.execute(plan["id"])
"""
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request

DEFAULT_FAST_URL = os.environ.get("RBF_FAST_URL", "http://192.168.55.1:8889")
DEFAULT_NET_URL = os.environ.get("RBF_NET_URL", "http://100.124.91.56:8889")


class CellError(RuntimeError):
    pass


def detect_url(explicit_url=None, fast_timeout=0.35):
    """Prueft zuerst die USB-C Fast Connection (192.168.55.1), sonst Fallback auf Tailscale/WLAN."""
    if explicit_url:
        return explicit_url.rstrip("/"), "explicit"
    env_url = os.environ.get("RBF_URL")
    if env_url:
        return env_url.rstrip("/"), "env"
    for url, mode in ((DEFAULT_FAST_URL, "usb-c-fast"), (DEFAULT_NET_URL, "network")):
        try:
            req = urllib.request.Request(url + "/login", method="GET")
            with urllib.request.urlopen(req, timeout=fast_timeout):
                return url.rstrip("/"), mode
        except urllib.error.HTTPError:
            # 401/302 bedeutet: Server antwortet!
            return url.rstrip("/"), mode
        except Exception:
            continue
    return DEFAULT_NET_URL.rstrip("/"), "network-fallback"


class _ArmProxy:
    def __init__(self, client, arm):
        self._client = client
        self._arm = arm

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)
        return lambda *args, **kwargs: self._client.call(f"{self._arm}.{method}", *args, **kwargs)

    def rgb_jpeg(self, cam="scene", annotate=False, quality=80):
        return self._client.image_jpeg(self._arm, cam=cam, annotate=annotate, quality=quality)


class CellClient:
    def __init__(self, url=None, password=None, owner=None, app="python-client", token=None, ttl_s=600):
        self.url, self.connection_mode = detect_url(url)
        self.password = password if password is not None else os.environ.get("RBF_PASSWORD", "")
        self.owner = owner or os.environ.get("RBF_OWNER") or os.environ.get("USER") or "team"
        self.app = app
        self.ttl_s = ttl_s
        self.token = token or os.environ.get("RBF_TOKEN")
        self._owned_token = False
        self._stop_hb = threading.Event()
        self._hb_thread = None

        self.orange = _ArmProxy(self, "orange")
        self.black = _ArmProxy(self, "black")
        self.so101 = _ArmProxy(self, "so101")

    def _headers(self, extra=None):
        h = {"Content-Type": "application/json"}
        if self.password:
            b64 = base64.b64encode(f"team:{self.password}".encode("utf-8")).decode("ascii")
            h["Authorization"] = f"Basic {b64}"
        if self.token:
            h["X-Cell-Token"] = self.token
        if extra:
            h.update(extra)
        return h

    def _request(self, method, path, payload=None, timeout=120, raw_bytes=False):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.url + path, data=data, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if raw_bytes:
                    return resp.status, body
                return resp.status, json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            try:
                err = json.loads(body)
            except Exception:
                err = {"error": body}
            raise CellError(f"HTTP {e.code}: {err.get('error', body)}") from e

    # --- Slot / Warteschlange ---
    def status(self):
        _, data = self._request("GET", "/api/cell/status", timeout=10)
        return data

    def claim(self, wait=True, poll_interval=2.0, timeout_s=None):
        """Uebernimmt den Kontroll-Slot fuer die gesamte Zelle (wartet ggf. in der Queue)."""
        if self.token:
            return self.token
        ticket_id = None
        deadline = time.time() + timeout_s if timeout_s else None
        while True:
            _, res = self._request("POST", "/api/cell/claim", {
                "owner": self.owner, "app": self.app, "ttl_s": self.ttl_s,
                "ticket_id": ticket_id, "wait": wait,
            }, timeout=10)
            if res.get("granted"):
                self.token = res["token"]
                self._owned_token = True
                self._start_heartbeat()
                return self.token
            if not wait:
                raise CellError(f"Zelle belegt durch: {res.get('status', {}).get('holder')}")
            ticket_id = res.get("ticket_id")
            if deadline and time.time() >= deadline:
                if ticket_id:
                    self._request("POST", "/api/cell/queue/leave", {"ticket_id": ticket_id}, timeout=5)
                raise TimeoutError("Wartezeit auf Kontroll-Slot abgelaufen.")
            time.sleep(poll_interval)

    def _start_heartbeat(self):
        self._stop_hb.clear()
        def loop():
            while not self._stop_hb.wait(max(15, self.ttl_s / 3)):
                if not self.token:
                    return
                try:
                    self._request("POST", "/api/cell/heartbeat", {"token": self.token, "ttl_s": self.ttl_s}, timeout=5)
                except Exception:
                    pass
        self._hb_thread = threading.Thread(target=loop, daemon=True)
        self._hb_thread.start()

    def release(self):
        self._stop_hb.set()
        if self.token and self._owned_token:
            try:
                self._request("POST", "/api/cell/release", {"token": self.token}, timeout=5)
            except Exception:
                pass
            self.token = None
            self._owned_token = False

    def __enter__(self):
        self.claim(wait=True)
        return self

    def __exit__(self, *_):
        self.release()

    # --- RUA Calls & Bilder ---
    def call(self, method, *args, **kwargs):
        _, res = self._request("POST", "/api/cell/call", {
            "method": method, "args": list(args), "kwargs": kwargs,
        })
        if not res.get("ok"):
            raise CellError(res.get("error", "Unbekannter Fehler"))
        return res.get("result")

    def image_jpeg(self, arm="orange", cam="scene", annotate=False, quality=80):
        q = f"?annotate={'1' if annotate else '0'}&quality={int(quality)}"
        _, data = self._request("GET", f"/api/cell/image/{arm}/{cam}.jpg{q}", timeout=15, raw_bytes=True)
        return data

    def stop(self):
        """Not-Aus: stoppt sofort alle Arme (funktioniert auch ohne Kontroll-Slot)."""
        _, res = self._request("POST", "/api/cell/stop", {}, timeout=5)
        return res

    def __getattr__(self, method):
        if method.startswith("_"):
            raise AttributeError(method)
        return lambda *args, **kwargs: self.call(method, *args, **kwargs)
