#!/usr/bin/env python3
"""ElRobot / ST3215 Kalibrier-Oberflaeche.

Startet einen kleinen Webserver und oeffnet die Oberflaeche im Browser.
Laeuft unter Windows, macOS und Linux/Jetson Nano (Python >= 3.6, nur pyserial noetig).

  python kalibrierung.py                 # lokal, Browser oeffnet sich
  python kalibrierung.py --host 0.0.0.0  # z. B. Jetson ohne Bildschirm: vom Laptop aus aufrufen

Zwei Verbindungswege:
  * Direkt (USB):  Servobus direkt ueber den seriellen Port (Station darf dann nicht laufen).
  * Station:       ueber die laufende NormaCore-Station (macOS/Linux). Ergebnis wird dort eingefroren,
                   damit IK-API & Co. die Kalibrierung sofort nutzen.

Das Programm bewegt nie einen Motor. Es schaltet nur das Drehmoment ab, setzt Offsets auf 0
und uebernimmt die von Hand abgefahrenen Gelenkbereiche.
"""
import argparse
import datetime
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import feetech  # noqa: E402
import station_link  # noqa: E402

DATA_DIR = os.path.join(HERE, "kalibrierungen")
MIN_SPAN = 300          # Schritte (~26 Grad): darunter gilt ein Gelenk als nicht bewegt
FULL_TURN = 4000        # darueber: Gelenk dreht (fast) ganz durch -> kein Anschlag

DEFAULT_NAMES = {
    1: "Gelenk 1 (Basis drehen)",
    2: "Gelenk 2 (Schulter)",
    3: "Gelenk 3",
    4: "Gelenk 4 (Ellbogen)",
    5: "Gelenk 5",
    6: "Gelenk 6 (Handgelenk)",
    7: "Gelenk 7 (Greifer drehen)",
    8: "Greifer (auf/zu)",
}


# ------------------------------------------------------------ Kalibrierung ---

class JointTrack(object):
    """Verfolgt die Position eines Gelenks ueber 0/4095 hinweg (entfaltet) und merkt Min/Max."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.last = None
        self.acc = None
        self.lo = None
        self.hi = None

    def feed(self, pos):
        if pos is None:
            return
        if self.last is None:
            self.acc = pos
            self.lo = self.hi = pos
        else:
            d = pos - self.last
            if d > 2048:
                d -= 4096
            elif d < -2048:
                d += 4096
            self.acc += d
            self.lo = min(self.lo, self.acc)
            self.hi = max(self.hi, self.acc)
        self.last = pos

    @property
    def span(self):
        return 0 if self.lo is None else self.hi - self.lo

    def arc(self):
        if self.lo is None:
            return None
        return {"min": self.lo % 4096, "max": self.hi % 4096, "mid": ((self.lo + self.hi) // 2) % 4096,
                "span": self.span}


class App(object):
    def __init__(self):
        self.lock = threading.RLock()
        self.mode = None            # "direct" | "station"
        self.bus = None             # FeetechBus
        self.station = None         # StationLink
        self.bus_serial = ""
        self.port = ""
        self.ids = []
        self.motors = {}            # id -> letzter Zustand
        self.tracks = {}
        self.measuring = False
        self.prepared = False       # Drehmoment aus + Offsets 0
        self.message = ""
        self.last_update = 0.0
        self.saved_file = ""
        self._poller = None
        self._stop = threading.Event()

    # -- Verbindung --------------------------------------------------------
    def connect_direct(self, device):
        self.disconnect()
        bus = feetech.FeetechBus(device)
        ids = bus.scan()
        if not ids:
            bus.close()
            raise IOError("Kein Servo antwortet an %s. Netzteil an? Richtiger Port? "
                          "Laeuft noch die Station (blockiert den Port)?" % device)
        with self.lock:
            self.mode, self.bus, self.ids = "direct", bus, ids
            self.port, self.bus_serial = device, bus.serial_number or device
            self._reset_state()
            for i in ids:
                st = bus.status(i)
                self.motors[i] = dict(st, position=bus.position(i), range_min=0, range_max=0, frozen=False,
                                      error=False)
        self._start_poller()

    def connect_station(self, url, bus_serial=None):
        self.disconnect()
        link = station_link.StationLink(url)
        deadline = time.time() + 5
        buses = []
        while time.time() < deadline and not buses:
            buses = link.buses()
            time.sleep(0.1)
        if not buses:
            link.close()
            raise IOError("Station verbunden, aber kein Servobus gemeldet. Arm angeschlossen und Netzteil an?")
        if bus_serial:
            chosen = [b for b in buses if b["serial"] == bus_serial]
            if not chosen:
                link.close()
                raise IOError("Bus %s nicht gefunden. Vorhanden: %s" % (bus_serial, ", ".join(b["serial"] for b in buses)))
            bus = chosen[0]
        else:
            bus = buses[0]
        with self.lock:
            self.mode, self.station = "station", link
            self.bus_serial, self.port = bus["serial"], bus["port"]
            self.ids = sorted(bus["motors"])
            self._reset_state()
            self.motors = bus["motors"]
            self.station_buses = [b["serial"] for b in buses]
        self._start_poller()

    def disconnect(self):
        self._stop.set()
        if self._poller:
            self._poller.join(2)
        self._stop.clear()
        with self.lock:
            if self.bus:
                self.bus.close()
            if self.station:
                self.station.close()
            self.bus = self.station = None
            self.mode = None
            self.ids, self.motors = [], {}
            self._reset_state()

    def _reset_state(self):
        self.tracks = {i: JointTrack() for i in self.ids}
        self.measuring = False
        self.prepared = False
        self.saved_file = ""

    def _start_poller(self):
        self._poller = threading.Thread(target=self._poll, name="poller")
        self._poller.daemon = True
        self._poller.start()

    def _poll(self):
        n = 0
        while not self._stop.is_set():
            try:
                if self.mode == "direct":
                    with self.lock:
                        for i in self.ids:
                            p = self.bus.position(i)
                            m = self.motors.setdefault(i, {})
                            m["position"] = p
                            m["error"] = p is None
                            if self.measuring:
                                self.tracks[i].feed(p)
                        if n % 20 == 0:   # Spannung/Drehmoment seltener
                            for i in self.ids:
                                self.motors[i].update(self.bus.status(i))
                    self.last_update = time.time()
                    time.sleep(0.01)
                elif self.mode == "station":
                    if not self.station.alive:
                        self.message = "Verbindung zur Station verloren: %s" % self.station.error
                        time.sleep(0.5)
                        continue
                    bus = [b for b in self.station.buses() if b["serial"] == self.bus_serial]
                    if bus:
                        with self.lock:
                            self.motors = bus[0]["motors"]
                            if self.measuring:
                                for i in self.ids:
                                    if i in self.motors:
                                        self.tracks[i].feed(self.motors[i]["position"])
                        self.last_update = self.station.latest_at
                    time.sleep(0.02)
                else:
                    time.sleep(0.1)
            except Exception as e:  # Port weg, Kabel gezogen ...
                self.message = "Fehler beim Lesen: %s" % e
                time.sleep(0.5)
            n += 1

    # -- Ablauf ------------------------------------------------------------
    def prepare(self):
        """Schritt 1: Drehmoment aus, Offsets 0 (Station: Reset)."""
        with self.lock:
            if self.mode == "direct":
                if not self.bus.torque_off(self.ids):
                    raise IOError("Drehmoment konnte nicht bei allen Motoren abgeschaltet werden")
                if not self.bus.zero_offsets(self.ids):
                    raise IOError("Offset konnte nicht bei allen Motoren zurueckgesetzt werden")
            elif self.mode == "station":
                self.station.torque_off(self.bus_serial, self.ids)
                self.station.reset_calibration(self.bus_serial)
            else:
                raise IOError("Nicht verbunden")
            self.measuring = False
        # Offsets wirken sofort, die Station meldet aber noch kurz alte Werte -> erst danach messen
        time.sleep(1.0)
        with self.lock:
            self.prepared = True
            for t in self.tracks.values():
                t.reset()
            self.measuring = True
            self.saved_file = ""

    def reset_joint(self, mid):
        with self.lock:
            if mid in self.tracks:
                self.tracks[mid].reset()

    def result(self):
        arcs = []
        for i in self.ids:
            a = self.tracks[i].arc()
            if a:
                a = dict(a, motor_id=i)
                arcs.append(a)
        return arcs

    def problems(self):
        out = []
        for i in self.ids:
            span = self.tracks[i].span
            if span < MIN_SPAN:
                out.append("%s: noch nicht (genug) bewegt" % DEFAULT_NAMES.get(i, "Motor %d" % i))
            elif span > FULL_TURN:
                out.append("%s: fast volle Umdrehung - kein Anschlag erkannt" % DEFAULT_NAMES.get(i, "Motor %d" % i))
        return out

    def save(self, force=False):
        with self.lock:
            if not self.prepared:
                raise IOError("Erst Schritt 1 (Vorbereiten) ausfuehren")
            probs = self.problems()
            if probs and not force:
                raise ValueError("; ".join(probs))
            if not os.path.isdir(DATA_DIR):
                os.makedirs(DATA_DIR)
            stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            safe = "".join(c if c.isalnum() else "_" for c in self.bus_serial)
            path = os.path.join(DATA_DIR, "kalibrierung_%s_%s.json" % (safe, stamp))
            doc = {
                "format": "normacore-st3215-arcs/1",
                "erstellt": stamp,
                "bus_serial": self.bus_serial,
                "port": self.port,
                "weg": self.mode,
                "hinweis": "Rohschritte, gemessen mit Offset 0. min/max/mid wie FreezeMotorArc der NormaCore-Station.",
                "arcs": self.result(),
            }
            with open(path, "w") as f:
                json.dump(doc, f, indent=2)
            self.saved_file = path
            return path

    def freeze_in_station(self, arcs=None, force=False):
        with self.lock:
            if self.mode != "station":
                raise IOError("Nur ueber den Weg 'Station' moeglich")
            if arcs is None:
                if not self.prepared:
                    raise IOError("Erst Schritt 1 (Vorbereiten) ausfuehren")
                probs = self.problems()
                if probs and not force:
                    raise ValueError("; ".join(probs))
                arcs = self.result()
            self.station.freeze_calibration(self.bus_serial, arcs)
            self.measuring = False
            return len(arcs)

    def snapshot(self):
        with self.lock:
            motors = []
            for i in self.ids:
                m = self.motors.get(i, {})
                t = self.tracks.get(i)
                motors.append({
                    "id": i,
                    "name": DEFAULT_NAMES.get(i, "Motor %d" % i),
                    "position": m.get("position"),
                    "voltage": m.get("voltage"),
                    "torque": m.get("torque"),
                    "frozen": m.get("frozen", False),
                    "station_range": [m.get("range_min", 0), m.get("range_max", 0)],
                    "error": m.get("error", False),
                    "track": None if t is None or t.lo is None else {
                        "lo": t.lo, "hi": t.hi, "span": t.span, "acc": t.acc},
                })
            return {
                "mode": self.mode,
                "bus_serial": self.bus_serial,
                "port": self.port,
                "station_buses": getattr(self, "station_buses", []),
                "prepared": self.prepared,
                "measuring": self.measuring,
                "age_ms": None if not self.last_update else int((time.time() - self.last_update) * 1000),
                "motors": motors,
                "problems": self.problems() if self.prepared else [],
                "min_span": MIN_SPAN,
                "saved_file": self.saved_file,
                "message": self.message,
            }


APP = App()


def list_saved():
    if not os.path.isdir(DATA_DIR):
        return []
    out = []
    for name in sorted(os.listdir(DATA_DIR), reverse=True):
        if name.endswith(".json"):
            try:
                with open(os.path.join(DATA_DIR, name)) as f:
                    doc = json.load(f)
                out.append({"file": name, "bus_serial": doc.get("bus_serial"), "erstellt": doc.get("erstellt"),
                            "motoren": len(doc.get("arcs", []))})
            except Exception:
                pass
    return out


# ------------------------------------------------------------------ HTTP -----

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "ui.html"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/api/state":
            self._json(APP.snapshot())
        elif self.path == "/api/ports":
            self._json({"pyserial": feetech.pyserial_available(), "ports": feetech.list_serial_ports(),
                        "platform": sys.platform, "python": sys.version.split()[0]})
        elif self.path == "/api/saved":
            self._json(list_saved())
        else:
            self._json({"error": "nicht gefunden"}, 404)

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(ln).decode("utf-8") or "{}")
        except ValueError:
            body = {}
        try:
            p = self.path
            if p == "/api/connect":
                if body.get("mode") == "station":
                    APP.connect_station(body.get("url") or "ws://localhost:18889/api", body.get("bus_serial"))
                else:
                    APP.connect_direct(body["device"])
                APP.message = ""
                self._json({"ok": True})
            elif p == "/api/disconnect":
                APP.disconnect()
                self._json({"ok": True})
            elif p == "/api/prepare":
                APP.prepare()
                self._json({"ok": True})
            elif p == "/api/reset_joint":
                APP.reset_joint(int(body["id"]))
                self._json({"ok": True})
            elif p == "/api/save":
                self._json({"ok": True, "file": APP.save(bool(body.get("force")))})
            elif p == "/api/freeze":
                arcs = None
                if body.get("file"):
                    with open(os.path.join(DATA_DIR, os.path.basename(body["file"]))) as f:
                        doc = json.load(f)
                    if doc.get("bus_serial") != APP.bus_serial and not body.get("force"):
                        raise ValueError("Datei gehoert zu Bus %s, verbunden ist %s" % (doc.get("bus_serial"), APP.bus_serial))
                    arcs = doc["arcs"]
                n = APP.freeze_in_station(arcs, bool(body.get("force")))
                self._json({"ok": True, "motoren": n})
            else:
                self._json({"error": "nicht gefunden"}, 404)
        except ValueError as e:
            self._json({"error": str(e), "kind": "warnung"}, 409)
        except Exception as e:
            self._json({"error": str(e)}, 500)


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    ap = argparse.ArgumentParser(description="ElRobot/ST3215 Kalibrier-Oberflaeche")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 = im Netzwerk erreichbar (z. B. Jetson)")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    srv = Server((args.host, args.port), Handler)
    url = "http://%s:%d" % ("localhost" if args.host in ("127.0.0.1", "0.0.0.0") else args.host, args.port)
    print("Kalibrier-Oberflaeche laeuft: %s" % url)
    if args.host == "0.0.0.0":
        try:
            ip = socket.gethostbyname(socket.gethostname())
            print("Im Netzwerk: http://%s:%d" % (ip, args.port))
        except Exception:
            pass
    print("Beenden mit Strg+C")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        APP.disconnect()


if __name__ == "__main__":
    main()
