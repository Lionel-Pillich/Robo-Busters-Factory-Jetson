"""Direkter Zugriff auf einen Feetech-ST3215-Servobus ueber USB (pyserial).

Laeuft unter Windows, macOS und Linux (Jetson). Python >= 3.6.
Dieses Modul bewegt nie einen Motor: es liest Positionen, schaltet das Drehmoment ab
und kann das Positions-Offset auf 0 zuruecksetzen (wie "Reset" in der NormaCore-Station).
"""
import threading
import time

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover - Hinweis kommt in der Oberflaeche
    serial = None
    list_ports = None

BAUD = 1000000
CH343_VID, CH343_PID = 0x1A86, 0x55D3   # Waveshare / Seeed Bus-Servo-Adapter

ADDR_OFFSET = 0x1F
ADDR_TORQUE = 0x28
ADDR_LOCK = 0x37
ADDR_POSITION = 0x38
ADDR_VOLTAGE = 0x3E

INSTR_PING, INSTR_READ, INSTR_WRITE = 0x01, 0x02, 0x03


def pyserial_available():
    return serial is not None


def list_serial_ports():
    """Alle seriellen Ports; Servo-Adapter (CH343) zuerst."""
    if list_ports is None:
        return []
    out = []
    for p in list_ports.comports():
        name = p.device
        # macOS: /dev/cu.* statt /dev/tty.* (tty blockiert beim Oeffnen)
        if name.startswith("/dev/tty.") and any(q.device == name.replace("/dev/tty.", "/dev/cu.")
                                                 for q in list_ports.comports()):
            continue
        if "Bluetooth" in name or "debug-console" in name:
            continue
        servo = (p.vid, p.pid) == (CH343_VID, CH343_PID)
        out.append({
            "device": name,
            "description": p.description or "",
            "serial": p.serial_number or "",
            "servo_adapter": servo,
        })
    out.sort(key=lambda d: (not d["servo_adapter"], d["device"]))
    return out


def _packet(sid, instr, params=b""):
    body = bytes([sid, len(params) + 2, instr]) + bytes(params)
    return b"\xff\xff" + body + bytes([(~sum(body)) & 0xFF])


def normalize_position(raw):
    """Vorzeichenbit (Bit 15) entfernen -> immer 0..4095 (wie die Station)."""
    if raw & 0x8000:
        return (4096 - (raw & 0x0FFF)) & 0x0FFF
    return raw & 0x0FFF


class FeetechBus(object):
    def __init__(self, device):
        if serial is None:
            raise RuntimeError("pyserial fehlt: python -m pip install pyserial")
        self.device = device
        self.ser = serial.Serial(device, BAUD, timeout=0.02, write_timeout=0.2)
        self.lock = threading.Lock()
        self.serial_number = ""
        for p in list_serial_ports():
            if p["device"] == device:
                self.serial_number = p["serial"]

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    # -- Rohes Protokoll ---------------------------------------------------
    def _txrx(self, sid, instr, params=b"", timeout=0.03):
        with self.lock:
            self.ser.reset_input_buffer()
            self.ser.write(_packet(sid, instr, params))
            raw = bytearray()
            deadline = time.time() + timeout
            while time.time() < deadline:
                chunk = self.ser.read(self.ser.in_waiting or 1)
                if chunk:
                    raw.extend(chunk)
                while len(raw) >= 4:
                    i = raw.find(b"\xff\xff")
                    if i < 0:
                        del raw[:-1]
                        break
                    del raw[:i]
                    if len(raw) < 4:
                        break
                    length = raw[3]
                    total = length + 4
                    if length < 2 or length > 250:
                        del raw[0]
                        continue
                    if len(raw) < total:
                        break
                    frame = bytes(raw[:total])
                    del raw[:total]
                    if (sum(frame[2:]) & 0xFF) != 0xFF:
                        continue
                    if frame[2] != sid:
                        continue  # Echo des eigenen Pakets o. ae.
                    return frame[4], frame[5:-1]
            return None

    def ping(self, sid):
        return self._txrx(sid, INSTR_PING, timeout=0.02) is not None

    def read(self, sid, addr, n, tries=3):
        for _ in range(tries):
            r = self._txrx(sid, INSTR_READ, bytes([addr, n]))
            if r is not None and len(r[1]) == n:
                return r[1]
        return None

    def write(self, sid, addr, data, tries=3):
        for _ in range(tries):
            r = self._txrx(sid, INSTR_WRITE, bytes([addr]) + bytes(data))
            if r is not None:
                return True
        return False

    # -- Hoehere Funktionen ------------------------------------------------
    def scan(self, ids=range(1, 21)):
        return [i for i in ids if self.ping(i)]

    def position(self, sid):
        d = self.read(sid, ADDR_POSITION, 2)
        if d is None:
            return None
        return normalize_position(d[0] | (d[1] << 8))

    def status(self, sid):
        """Position, Spannung, Drehmoment, Offset eines Motors (None bei Fehler)."""
        d = self.read(sid, ADDR_TORQUE, 1)
        v = self.read(sid, ADDR_VOLTAGE, 1)
        o = self.read(sid, ADDR_OFFSET, 2)
        return {
            "torque": None if d is None else bool(d[0]),
            "voltage": None if v is None else v[0] / 10.0,
            "offset_raw": None if o is None else (o[0] | (o[1] << 8)),
        }

    def torque_off(self, ids):
        return all(self.write(i, ADDR_TORQUE, [0]) for i in ids)

    def zero_offsets(self, ids):
        """Offset im EEPROM auf 0 (wie Station 'Reset'). Motoren bewegen sich dabei nicht."""
        ok = True
        for i in ids:
            ok &= self.write(i, ADDR_TORQUE, [0])
            ok &= self.write(i, ADDR_LOCK, [0])          # EEPROM entsperren
            ok &= self.write(i, ADDR_OFFSET, [0, 0])
            ok &= self.write(i, ADDR_LOCK, [1])          # wieder sperren
        return ok
