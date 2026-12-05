#!/usr/bin/env python3
"""HTTP/JSON + JPEG Bruecke zwischen Jetson-Gateway (127.0.0.1:8040) und `rua serve` (127.0.0.1:6021).

Laeuft im `pixi`-Environment von `vendor/rua`, damit `rua_agent`, `numpy` und `PIL` verfuegbar sind.
Das Gateway selbst bleibt dadurch frei von Fremdpaketen und regelt Passwort, Kontroll-Slot und Queue.
"""
import argparse
import base64
import io
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np
from PIL import Image

from rua_agent.rpc import HarnessError, Remote, SERVER_ADDR


def _encode_jpeg(arr, quality=80):
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    img = Image.fromarray(arr)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(quality))
    return buf.getvalue(), img.width, img.height


def _to_jsonable(obj, jpeg_quality=80):
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        if obj.dtype == np.uint8 and obj.ndim in (2, 3) and obj.shape[0] >= 32 and obj.shape[1] >= 32:
            if obj.ndim == 2 or obj.shape[2] in (3, 4):
                data, w, h = _encode_jpeg(obj[..., :3] if obj.ndim == 3 else obj, quality=jpeg_quality)
                return {
                    "_type": "image/jpeg",
                    "width": w,
                    "height": h,
                    "jpeg_b64": base64.b64encode(data).decode("ascii"),
                }
        return obj.tolist()
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v, jpeg_quality) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v, jpeg_quality) for v in obj]
    return str(obj)


class BridgeState:
    def __init__(self, addr):
        self.addr = addr
        self._lock = threading.Lock()
        self._remote = None

    def _get_remote(self):
        with self._lock:
            if self._remote is None:
                self._remote = Remote(address=self.addr, retries=1)
            return self._remote

    def _reset(self):
        with self._lock:
            self._remote = None

    def call(self, method, args=(), kwargs=None):
        kwargs = kwargs or {}
        for attempt in range(2):
            try:
                r = self._get_remote()
                return r.call(method, *args, **kwargs)
            except (EOFError, OSError, BrokenPipeError, ConnectionResetError):
                self._reset()
                if attempt == 1:
                    raise

    def stop_now(self):
        # Eigene Verbindung, damit Not-Aus niemals hinter einem laufenden Call wartet
        r = Remote(address=self.addr, retries=1)
        return r.call("stop")


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, data):
            self._send(code, json.dumps(data, ensure_ascii=False))

        def do_GET(self):
            parts = urlsplit(self.path)
            path = parts.path
            qs = parse_qs(parts.query)

            if path == "/health":
                try:
                    desc = state.call("describe")
                    return self._json(200, {"ok": True, "connected": True, "arms": sorted(desc.keys()), "describe": desc})
                except Exception as e:
                    return self._json(200, {"ok": True, "connected": False, "error": str(e), "arms": []})

            if path.startswith("/image/"):
                # /image/<arm>/<cam>.jpg  z.B. /image/orange/scene.jpg?annotate=1&quality=80
                rest = path[len("/image/"):].strip("/")
                segs = rest.split("/")
                if len(segs) != 2:
                    return self._json(400, {"error": "Erwartet: /image/<arm>/<cam>.jpg"})
                arm, cam = segs[0], segs[1]
                if cam.endswith(".jpg") or cam.endswith(".jpeg"):
                    cam = cam.rsplit(".", 1)[0]
                annotate = qs.get("annotate", ["0"])[0] in ("1", "true", "yes")
                quality = int(qs.get("quality", ["80"])[0])
                method = f"{arm}.annotate" if annotate else f"{arm}.rgb"
                try:
                    arr = state.call(method, (cam,), {})
                    if not isinstance(arr, np.ndarray):
                        return self._json(500, {"error": f"Unerwartetes Bildformat von {method}"})
                    data, _, _ = _encode_jpeg(arr[..., :3] if arr.ndim == 3 else arr, quality=quality)
                    return self._send(200, data, "image/jpeg")
                except HarnessError as e:
                    return self._json(400, {"error": str(e)})
                except Exception as e:
                    return self._json(503, {"error": f"RUA nicht erreichbar: {e}"})

            return self._json(404, {"error": "Unbekannter Pfad"})

        def do_POST(self):
            parts = urlsplit(self.path)
            path = parts.path
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(ln, 8 * 1024 * 1024)) if ln > 0 else b"{}"

            if path == "/stop":
                try:
                    res = state.stop_now()
                    return self._json(200, {"ok": True, "result": _to_jsonable(res)})
                except Exception as e:
                    return self._json(503, {"ok": False, "error": str(e)})

            if path == "/call":
                try:
                    req = json.loads(raw.decode("utf-8"))
                except Exception as e:
                    return self._json(400, {"ok": False, "error": f"Ungueltiges JSON: {e}"})
                method = req.get("method")
                if not method or not isinstance(method, str):
                    return self._json(400, {"ok": False, "error": "Feld 'method' fehlt"})
                args = req.get("args") or []
                kwargs = req.get("kwargs") or {}
                quality = int(req.get("jpeg_quality", 80))
                try:
                    val = state.call(method, tuple(args), kwargs)
                    return self._json(200, {"ok": True, "result": _to_jsonable(val, jpeg_quality=quality)})
                except HarnessError as e:
                    return self._json(400, {"ok": False, "error": str(e), "error_type": "HarnessError"})
                except ConnectionRefusedError as e:
                    return self._json(503, {"ok": False, "error": str(e), "error_type": "ConnectionRefused"})
                except Exception as e:
                    return self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

            return self._json(404, {"error": "Unbekannter Pfad"})

    return Handler


def main():
    ap = argparse.ArgumentParser(description="HTTP/JSON Bruecke zu rua serve")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("RUA_BRIDGE_PORT", "8040")))
    ap.add_argument("--rpc-host", default=SERVER_ADDR[0])
    ap.add_argument("--rpc-port", type=int, default=SERVER_ADDR[1])
    args = ap.parse_args()

    state = BridgeState((args.rpc_host, args.rpc_port))
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(f"RUA-Bridge laeuft auf http://{args.host}:{args.port} -> RPC {args.rpc_host}:{args.rpc_port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
