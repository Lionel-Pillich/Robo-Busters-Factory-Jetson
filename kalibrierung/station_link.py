"""Verbindung zur NormaCore-Station ueber deren WebSocket (ws://<host>:8889/api).

Nur Standardbibliothek (kein websockets/protobuf noetig), Python >= 3.6.
Liest den Strom 'st3215/inference' (Motorzustaende) und schreibt Befehle in die Queue 'commands':
  - Drehmoment aus (sync write 0x28 = 0)
  - ResetCalibration  (Station setzt Offsets auf 0, vergisst alte Grenzen)
  - FreezeCalibration (mit unseren gemessenen Boegen; Station schreibt Offset und friert ein)
Feldnummern aus protobufs/normfs/normfs.proto, protobufs/station/commands.proto,
protobufs/drivers/st3215/st3215.proto (norma-core).
"""
import base64
import os
import socket
import struct
import threading
import time
from urllib.parse import urlparse

# ---------------------------------------------------------------- Protobuf ---


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_int(field, value):
    if not value:
        return b""
    return _varint(field << 3 | 0) + _varint(value)


def pb_bytes(field, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return _varint(field << 3 | 2) + _varint(len(data)) + data


def pb_msg(field, data):
    """Eingebettete Nachricht (auch leer, damit 'gesetzt' erkannt wird)."""
    return _varint(field << 3 | 2) + _varint(len(data)) + data


def pb_decode(buf):
    """Flache Dekodierung: {feld: [werte]} (varint -> int, length -> bytes)."""
    fields = {}
    i, n = 0, len(buf)
    while i < n:
        key, i = _read_varint(buf, i)
        field, wtype = key >> 3, key & 7
        if wtype == 0:
            val, i = _read_varint(buf, i)
        elif wtype == 2:
            ln, i = _read_varint(buf, i)
            val = bytes(buf[i:i + ln])
            i += ln
        elif wtype == 1:
            val = bytes(buf[i:i + 8])
            i += 8
        elif wtype == 5:
            val = bytes(buf[i:i + 4])
            i += 4
        else:
            raise ValueError("unbekannter Wire-Type %d" % wtype)
        fields.setdefault(field, []).append(val)
    return fields


def _read_varint(buf, i):
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def _first(fields, f, default=None):
    v = fields.get(f)
    return v[0] if v else default


# ---------------------------------------------------------------- WebSocket --


class MiniWebSocket(object):
    def __init__(self, url, timeout=5.0):
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path or "/"
        req = ("GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n") % (path, u.hostname, u.port or 80, key)
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise IOError("Station hat die Verbindung geschlossen")
            head += chunk
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise IOError("WebSocket-Handshake fehlgeschlagen: %r" % status)
        self.buf = bytearray(head.split(b"\r\n\r\n", 1)[1])
        self.sock.settimeout(None)
        self.send_lock = threading.Lock()

    def _recv_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise IOError("Verbindung zur Station getrennt")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def send_binary(self, payload, opcode=0x2):
        header = bytearray([0x80 | opcode])
        ln = len(payload)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", ln)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", ln)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.send_lock:
            self.sock.sendall(bytes(header) + masked)

    def recv(self):
        """Naechste vollstaendige Nachricht (bytes). Ping wird beantwortet."""
        message = bytearray()
        while True:
            b1, b2 = self._recv_exact(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if b2 & 0x80 else None
            data = self._recv_exact(ln)
            if mask:
                data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
            if opcode == 0x9:
                self.send_binary(data, opcode=0xA)
                continue
            if opcode == 0x8:
                raise IOError("Station hat die Verbindung geschlossen")
            if opcode in (0x1, 0x2, 0x0):
                message += data
                if fin:
                    return bytes(message)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------- Station ----

INFERENCE_QUEUE = "st3215/inference"
COMMANDS_QUEUE = "commands"
FOLLOW_READ_ID = 1
RR_START, RR_ENTRY = 0, 1


def _u16(state, addr):
    if len(state) < addr + 2:
        return 0
    return state[addr] | (state[addr + 1] << 8)


def _position(state):
    raw = _u16(state, 0x38)
    if raw & 0x8000:
        return (4096 - (raw & 0x0FFF)) & 0x0FFF
    return raw & 0x0FFF


def parse_inference(data):
    """InferenceState -> [{serial, port, motors: {id: {...}}}]."""
    buses = []
    for bus_raw in pb_decode(data).get(10, []):
        b = pb_decode(bus_raw)
        bus_info = pb_decode(_first(b, 1, b""))
        motors = {}
        for m_raw in b.get(10, []):
            m = pb_decode(m_raw)
            state = _first(m, 5, b"")
            mid = _first(m, 1, 0)
            motors[mid] = {
                "position": _position(state) if len(state) > 0x39 else None,
                "torque": bool(state[0x28]) if len(state) > 0x28 else None,
                "voltage": state[0x3E] / 10.0 if len(state) > 0x3E else None,
                "offset_raw": _u16(state, 0x1F),
                "range_min": _first(m, 10, 0),
                "range_max": _first(m, 11, 0),
                "frozen": bool(_first(m, 14, 0)),
                "error": 6 in m,
            }
        buses.append({
            "serial": _first(bus_info, 4, b"").decode("utf-8", "replace"),
            "port": _first(bus_info, 1, b"").decode("utf-8", "replace"),
            "motors": motors,
        })
    return buses


def _st3215_command(bus_serial, field, body):
    """st3215.Command{target_bus_serial=1, <field>=body} eingepackt in StationCommandsPack."""
    cmd = pb_bytes(1, bus_serial) + pb_msg(field, body)
    driver_cmd = pb_bytes(1, os.urandom(16)) + pb_int(2, 0) + pb_bytes(3, cmd)  # STC_ST3215_COMMAND = 0
    return pb_msg(10, driver_cmd)  # StationCommandsPack.commands


class StationLink(object):
    def __init__(self, url):
        self.url = url
        self.ws = MiniWebSocket(url)
        self.latest = None
        self.latest_at = 0.0
        self.error = None
        self._write_id = 1
        self._acks = {}
        self._cv = threading.Condition()
        self._handshake()
        self._follow()
        self._thread = threading.Thread(target=self._loop, name="station-link")
        self._thread.daemon = True
        self._thread.start()

    def _handshake(self):
        self.ws.send_binary(pb_msg(1, pb_int(1, 1)))   # ClientRequest.setup{version=1}
        deadline = time.time() + 10
        while time.time() < deadline:
            resp = pb_decode(self.ws.recv())
            if 1 in resp:
                return
        raise IOError("Station antwortet nicht auf den Handshake")

    def _follow(self):
        offset = pb_msg(1, pb_bytes(1, b"\x00")) + pb_int(2, 1)          # Id{raw=0}, OT_SHIFT_FROM_TAIL
        read = pb_int(1, FOLLOW_READ_ID) + pb_bytes(2, INFERENCE_QUEUE) + pb_int(3, 1) + pb_msg(10, offset)
        self.ws.send_binary(pb_msg(11, read))

    def _loop(self):
        try:
            while True:
                resp = pb_decode(self.ws.recv())
                if 11 in resp:
                    r = pb_decode(resp[11][0])
                    if _first(r, 1, 0) == FOLLOW_READ_ID and _first(r, 2, 0) == RR_ENTRY:
                        self.latest = _first(r, 11, b"")
                        self.latest_at = time.time()
                elif 10 in resp:
                    w = pb_decode(resp[10][0])
                    with self._cv:
                        self._acks[_first(w, 1, 0)] = _first(w, 2, 0)
                        self._cv.notify_all()
        except Exception as e:
            self.error = str(e)

    @property
    def alive(self):
        return self.error is None

    def buses(self):
        if not self.latest:
            return []
        return parse_inference(self.latest)

    def _write(self, pack, timeout=5.0):
        with self._cv:
            wid = self._write_id
            self._write_id += 1
        write = pb_int(1, wid) + pb_bytes(2, COMMANDS_QUEUE) + pb_bytes(10, pack)
        self.ws.send_binary(pb_msg(10, write))
        deadline = time.time() + timeout
        with self._cv:
            while wid not in self._acks:
                left = deadline - time.time()
                if left <= 0:
                    raise IOError("Station hat den Befehl nicht bestaetigt")
                self._cv.wait(left)
            if self._acks.pop(wid) != 0:
                raise IOError("Station hat den Befehl abgelehnt")

    def torque_off(self, bus_serial, ids):
        writes = b"".join(pb_msg(2, pb_int(1, i) + pb_bytes(2, b"\x00")) for i in ids)
        body = pb_int(1, 0x28) + writes                                  # ST3215SyncWriteCommand
        self._write(_st3215_command(bus_serial, 16, body))

    def reset_calibration(self, bus_serial):
        self._write(_st3215_command(bus_serial, 14, pb_int(1, 1)))

    def freeze_calibration(self, bus_serial, arcs):
        """arcs: [{motor_id, min, max, mid}] in Rohschritten (gemessen mit Offset 0)."""
        body = pb_int(1, 1)
        for a in arcs:
            arc = (pb_int(1, a["motor_id"]) + pb_int(2, a["min"]) + pb_int(3, a["max"]) + pb_int(4, a["mid"]))
            body += pb_msg(2, arc)
        self._write(_st3215_command(bus_serial, 15, body))

    def close(self):
        self.ws.close()
