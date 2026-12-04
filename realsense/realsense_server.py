#!/usr/bin/env python3
"""Intel RealSense (D435/D435f) als kleiner HTTP-Dienst neben der NormaCore-Station.

Die Station kann die RealSense nicht nutzen (macOS liefert nur den IR-Kanal im Format 2vuy, das die
Station nicht kennt; Tiefe gar nicht). Dieser Dienst liest Farbe + Tiefe ueber librealsense und stellt sie bereit:

  GET /                         Live-Ansicht (Farbe | Tiefe), Klick ins Bild = 3D-Punkt
  GET /api/info                 Geraet, Seriennummer, Firmware, Intrinsics
  GET /api/color.jpg            neuestes Farbbild
  GET /api/depth.jpg            Tiefenbild eingefaerbt (auf Farbbild ausgerichtet)
  GET /api/point?x=320&y=240    Tiefe in Metern + 3D-Punkt (Kamerakoordinaten, m) fuer ein Farbpixel
  GET /api/cameras              alle gefundenen RealSense (Index, Seriennummer, Name, Status)
  GET /api/<n>/color.jpg ...    dasselbe fuer Kamera n (0, 1, ... sortiert nach Seriennummer)
                                oder /api/<seriennummer>/...; ohne Nummer = Kamera 0

Start:  python realsense_server.py [--port 8030] [--host 0.0.0.0]
macOS:  braucht sudo (librealsense meldet sonst "failed to set power state"):
        sudo .venv/bin/python realsense_server.py
"""
import argparse
import io
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlparse

import numpy as np
import pyrealsense2 as rs
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))


class Camera(object):
    def __init__(self, serial, width, height, fps):
        self.serial = serial
        self.width, self.height, self.fps = width, height, fps
        self.lock = threading.Lock()
        self.color = None       # HxWx3 uint8 RGB
        self.depth = None       # HxW uint16 (auf Farbe ausgerichtet)
        self.stamp = 0.0
        self.error = None
        self.info = {}
        self.intr = None
        self.depth_scale = 0.001
        t = threading.Thread(target=self._run, name="realsense-%s" % serial)
        t.daemon = True
        t.start()

    def _run(self):
        while True:
            try:
                self._capture()
            except Exception as e:  # Kabel gezogen, Geraet belegt ...
                self.error = str(e)
                time.sleep(5)

    def _capture(self):
        ctx = CTX
        with USB_LOCK:   # librealsense auf macOS: Geraete nacheinander oeffnen, nie parallel
            dev = None
            for d in ctx.query_devices():
                if d.get_info(rs.camera_info.serial_number) == self.serial:
                    dev = d
            if dev is None:
                raise IOError("RealSense %s nicht angeschlossen (USB-3-Kabel/Port?)" % self.serial)
            pipe = rs.pipeline(ctx)
            cfg = rs.config()
            cfg.enable_device(self.serial)
            cfg.enable_stream(rs.stream.color, self.width, self.height, rs.format.rgb8, self.fps)
            cfg.enable_stream(rs.stream.depth, self.width, self.height, rs.format.z16, self.fps)
            profile = pipe.start(cfg)
            time.sleep(1)
        try:
            self.depth_scale = profile.get_device().first_depth_sensor().get_depth_scale()
            cs = profile.get_stream(rs.stream.color).as_video_stream_profile()
            self.intr = cs.get_intrinsics()
            self.info = {
                "name": dev.get_info(rs.camera_info.name),
                "serial": dev.get_info(rs.camera_info.serial_number),
                "firmware": dev.get_info(rs.camera_info.firmware_version),
                "usb": dev.get_info(rs.camera_info.usb_type_descriptor)
                if dev.supports(rs.camera_info.usb_type_descriptor) else "",
                "width": self.intr.width, "height": self.intr.height, "fps": self.fps,
                "intrinsics": {"fx": self.intr.fx, "fy": self.intr.fy, "ppx": self.intr.ppx, "ppy": self.intr.ppy,
                               "model": str(self.intr.model), "coeffs": list(self.intr.coeffs)},
                "depth_scale_m": self.depth_scale,
            }
            align = rs.align(rs.stream.color)
            self.error = None
            while True:
                frames = align.process(pipe.wait_for_frames(5000))
                c, d = frames.get_color_frame(), frames.get_depth_frame()
                if not c or not d:
                    continue
                with self.lock:
                    self.color = np.asanyarray(c.get_data()).copy()
                    self.depth = np.asanyarray(d.get_data()).copy()
                    self.stamp = time.time()
        finally:
            try:
                pipe.stop()
            except Exception:
                pass

    def snapshot(self):
        with self.lock:
            return self.color, self.depth, self.stamp

    def point(self, x, y):
        _, depth, _ = self.snapshot()
        if depth is None:
            raise IOError("noch kein Bild")
        h, w = depth.shape
        x, y = int(x), int(y)
        if not (0 <= x < w and 0 <= y < h):
            raise ValueError("Pixel ausserhalb des Bildes (%dx%d)" % (w, h))
        # Median in 5x5 gegen Loecher/Rauschen
        win = depth[max(0, y - 2):y + 3, max(0, x - 2):x + 3].astype(np.float64)
        win = win[win > 0]
        if win.size == 0:
            return {"x": x, "y": y, "depth_m": None, "point_m": None, "hinweis": "keine Tiefe an dieser Stelle"}
        z = float(np.median(win)) * self.depth_scale
        p = rs.rs2_deproject_pixel_to_point(self.intr, [float(x), float(y)], z)
        return {"x": x, "y": y, "depth_m": round(z, 4), "point_m": [round(v, 4) for v in p],
                "frame": "Kamera: X rechts, Y unten, Z nach vorn (Meter)"}


def to_jpeg(arr, quality=85):
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def colorize(depth, max_m, scale):
    d = depth.astype(np.float32) * scale
    valid = d > 0
    t = np.clip(d / max_m, 0, 1)
    # nah = rot/gelb, fern = blau; keine Tiefe = schwarz
    r = np.clip(1.5 - np.abs(4 * t - 1), 0, 1)
    g = np.clip(1.5 - np.abs(4 * t - 2), 0, 1)
    b = np.clip(1.5 - np.abs(4 * t - 3), 0, 1)
    img = (np.stack([r, g, b], -1) * 255).astype(np.uint8)
    img[~valid] = 0
    return img


MAX_DEPTH_M = 1.5
SIZE = (640, 480, 30)
CTX = None          # ein gemeinsamer librealsense-Kontext fuer alle Kameras
CAMS = {}            # Seriennummer -> Camera
CAMS_LOCK = threading.Lock()
USB_LOCK = threading.Lock()
ONLY_SERIAL = None   # --serial: dieser Prozess nutzt nur diese eine Kamera


def discover_loop():
    """Findet neu angesteckte RealSense; jede bekommt einen eigenen Aufnahme-Thread."""
    while True:
        try:
            with USB_LOCK:
                found = [(d.get_info(rs.camera_info.serial_number), d.get_info(rs.camera_info.name))
                         for d in CTX.query_devices()]
            for sn, name in found:
                if ONLY_SERIAL and sn != ONLY_SERIAL:
                    continue
                with CAMS_LOCK:
                    if sn not in CAMS:
                        print("RealSense gefunden: %s (%s)" % (name, sn), flush=True)
                        CAMS[sn] = Camera(sn, *SIZE)
        except Exception as e:
            print("Suche fehlgeschlagen: %s" % e, flush=True)
        time.sleep(10)


def cam_list():
    with CAMS_LOCK:
        return [CAMS[k] for k in sorted(CAMS)]


def pick(key):
    cams = cam_list()
    if key is None:
        key = "0"
    for c in cams:
        if c.serial == key:
            return c
    if key.isdigit() and int(key) < len(cams):
        return cams[int(key)]
    raise LookupError("keine RealSense %s (gefunden: %d)" % (key, len(cams)))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, data, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", code)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path, key = u.path, None
        parts = path.split("/")          # ["", "api", "<n>", "color.jpg"]
        if len(parts) == 4 and parts[1] == "api" and parts[2] not in ("", "info"):
            key, path = parts[2], "/api/" + parts[3]
        try:
            if path == "/api/cameras":
                return self._json({"cameras": [{"index": i, "serial": c.serial, "name": c.info.get("name"),
                                                "ok": c.snapshot()[0] is not None, "error": c.error}
                                               for i, c in enumerate(cam_list())]})
            try:
                CAM = pick(key)
            except LookupError as e:
                if path in ("/", "/index.html"):
                    CAM = None
                else:
                    return self._json({"error": str(e)}, 503)
            if path in ("/", "/index.html"):
                with open(os.path.join(HERE, "viewer.html"), "rb") as f:
                    self._send(f.read(), "text/html; charset=utf-8")
            elif path == "/api/info":
                color, _, stamp = CAM.snapshot()
                self._json({"ok": color is not None, "error": CAM.error, "device": CAM.info,
                            "frame_age_ms": None if not stamp else int((time.time() - stamp) * 1000)})
            elif path in ("/api/color.jpg", "/api/depth.jpg"):
                color, depth, _ = CAM.snapshot()
                if color is None:
                    return self._json({"error": CAM.error or "noch kein Bild"}, 503)
                img = color if path == "/api/color.jpg" else colorize(depth, MAX_DEPTH_M, CAM.depth_scale)
                self._send(to_jpeg(img), "image/jpeg")
            elif path == "/api/point":
                self._json(CAM.point(q["x"][0], q["y"][0]))
            else:
                self._json({"error": "nicht gefunden"}, 404)
        except (KeyError, ValueError) as e:
            self._json({"error": "Parameter: %s" % e}, 400)
        except Exception as e:
            self._json({"error": str(e)}, 503)


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    global MAX_DEPTH_M, SIZE, CTX, ONLY_SERIAL
    ap = argparse.ArgumentParser(description="RealSense HTTP-Dienst")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8030)
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--max-depth", type=float, default=1.5, help="Meter fuer die Farbskala")
    ap.add_argument("--serial", help="nur diese RealSense nutzen (fuer einen Prozess je Kamera)")
    args = ap.parse_args()
    ONLY_SERIAL = args.serial
    MAX_DEPTH_M = args.max_depth
    SIZE = (args.width, args.height, args.fps)
    CTX = rs.context()
    t = threading.Thread(target=discover_loop, name="realsense-suche")
    t.daemon = True
    t.start()
    srv = Server((args.host, args.port), Handler)
    print("RealSense-Dienst: http://localhost:%d  (Strg+C beendet)" % args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
