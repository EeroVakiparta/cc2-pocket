#!/usr/bin/env python3
"""A pretend Centauri Carbon 2 for trying cc2-pocket without a printer.

    python tools/fake_printer.py            # broker on 127.0.0.1:18830, camera on :18080

It speaks enough of the printer's MQTT protocol for the page: registration, status
(1002 and 6000 pushes), file list, CANVAS trays, start / pause / resume / stop, the
camera switch and PING. A print "runs" in about three minutes. The camera only sends
frames after it was switched on (method 1042), like the real printer in cloud mode.
"""
from __future__ import annotations

import argparse
import io
import json
import socketserver
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cc2pocket.mqtt import enc_len, enc_str  # noqa: E402

SN = "FAKE0000000001"
CODE = "fake-code"

FILES = [
    {"filename": "ECC2_0.4_cable_clip_x8_PETG_0.2_42m.gcode", "size": 2_400_000, "create_time": 1798400000,
     "layer": 60, "print_time": 2520, "total_filament_used": 18.4, "type": "file",
     "color_map": [{"t": 0, "color": "#161616", "name": "PETG"}]},
    {"filename": "ECC2_0.4_drawer_insert_PLA_0.2_3h12m.gcode", "size": 9_800_000, "create_time": 1798300000,
     "layer": 210, "print_time": 11520, "total_filament_used": 96.1, "type": "file",
     "color_map": [{"t": 0, "color": "#F2F2F2", "name": "PLA"}]},
    {"filename": "ECC2_0.4_test_cube_PLA_0.2_18m.gcode", "size": 600_000, "create_time": 1798200000,
     "layer": 100, "print_time": 1080, "total_filament_used": 4.2, "type": "file",
     "color_map": [{"t": 0, "color": "#2850DF", "name": "PLA"}]},
]
TRAYS = [
    {"tray_id": 0, "brand": "ELEGOO", "filament_type": "PETG", "filament_name": "Rapid PETG",
     "filament_color": "#161616", "min_nozzle_temp": 230, "max_nozzle_temp": 260, "status": 1},
    {"tray_id": 1, "brand": "ELEGOO", "filament_type": "PLA", "filament_name": "PLA+",
     "filament_color": "#F2F2F2", "min_nozzle_temp": 190, "max_nozzle_temp": 230, "status": 1},
    {"tray_id": 2, "brand": "Generic", "filament_type": "PLA", "filament_name": "PLA",
     "filament_color": "#2850DF", "min_nozzle_temp": 190, "max_nozzle_temp": 230, "status": 1},
    {"tray_id": 3, "brand": "", "filament_type": "", "filament_name": "", "filament_color": "",
     "min_nozzle_temp": 0, "max_nozzle_temp": 0, "status": 0},
]


class Printer:
    """The pretend machine. `tick()` advances it; everything is guarded by one lock."""
    RUN_SECONDS = 180
    STEP = 3.0          # seconds a pausing / resuming / stopping step takes

    def __init__(self):
        self.lock = threading.Lock()
        self.status, self.sub = 1, 0
        self.file, self.total_layers, self.print_time = "", 0, 0
        self.progress = 0.0
        self.nozzle, self.bed, self.chamber = 24.0, 23.0, 22.0
        self.nozzle_t = self.bed_t = 0
        self.errors: list[int] = []
        self.camera_on = False
        self.started: list[dict] = []      # every accepted 1020 payload, for tests
        self.until = 0.0                   # when a transitional sub-status ends
        self.next_sub = 0

    def full(self) -> dict:
        left = int(self.print_time * (100 - self.progress) / 100) if self.file else 0
        return {
            "error_code": 0,
            "machine_status": {"status": self.status, "sub_status": self.sub,
                               "exception_status": list(self.errors), "progress": int(self.progress)},
            "print_status": {"filename": self.file, "current_layer": int(self.total_layers * self.progress / 100),
                             "total_layer": self.total_layers, "progress": int(self.progress),
                             "print_duration": int(self.print_time * self.progress / 100),
                             "remaining_time_sec": left},
            "extruder": {"temperature": round(self.nozzle, 1), "target": self.nozzle_t},
            "heater_bed": {"temperature": round(self.bed, 1), "target": self.bed_t},
            "ztemperature_sensor": {"temperature": round(self.chamber, 1)},
        }

    def _to(self, sub: int, then: int = 0, after: float = 0.0) -> None:
        self.sub, self.next_sub, self.until = sub, then, time.monotonic() + after if then else 0.0

    def tick(self, dt: float) -> None:
        with self.lock:
            def approach(v, target, rate):
                return v + max(-rate * dt, min(rate * dt, target - v))
            self.nozzle = approach(self.nozzle, self.nozzle_t or 24, 25)
            self.bed = approach(self.bed, self.bed_t or 23, 6)
            self.chamber = approach(self.chamber, 38 if self.status == 2 else 22, 0.3)
            if self.until and time.monotonic() >= self.until:
                self.sub, self.until = self.next_sub, 0.0
                if self.sub in (2504, 2077):
                    if self.sub == 2504:
                        self.progress = 0.0
                    self.status, self.sub = 1, 0
                    self.nozzle_t = self.bed_t = 0
            if self.status == 2:
                if self.sub == 1405 and self.bed >= self.bed_t - 1:
                    self.sub = 1045
                elif self.sub == 1045 and self.nozzle >= self.nozzle_t - 2:
                    self.sub = 2075
                elif self.sub == 2075:
                    self.progress = min(100.0, self.progress + 100 * dt / self.RUN_SECONDS)
                    if self.progress >= 100:
                        self._to(2077, 2077, 0.1)

    def command(self, method: int, params: dict) -> dict:
        with self.lock:
            if method == 1020:
                if self.status != 1:
                    return {"error_code": 1009}
                f = next((f for f in FILES if f["filename"] == params.get("filename")), None)
                if f is None:
                    return {"error_code": 1021}
                self.started.append(params)
                self.status, self.sub, self.file = 2, 1405, f["filename"]
                self.total_layers, self.print_time, self.progress = f["layer"], f["print_time"], 0.0
                self.nozzle_t, self.bed_t = 245, 70
            elif method == 1021:
                if self.status != 2 or self.sub not in (2075, 1405, 1045):
                    return {"error_code": 1010}
                self._to(2501, 2502, self.STEP)
            elif method == 1023:
                if self.status != 2 or self.sub not in (2502, 2505):
                    return {"error_code": 1010}
                self._to(2401, 2075, self.STEP)
            elif method == 1022:
                if self.status != 2:
                    return {"error_code": 1010}
                self._to(2503, 2504, self.STEP)
            elif method == 1042:
                self.camera_on = bool(params.get("enable"))
            return {"error_code": 0}


def _pkt(ptype: int, body: bytes) -> bytes:
    return bytes([ptype]) + enc_len(len(body)) + body


class Broker(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    TICK = 1.0

    def __init__(self, addr, printer: Printer, code: str = CODE):
        super().__init__(addr, BrokerHandler)
        self.printer, self.code = printer, code
        self.clients: set = set()
        self.published: list[tuple[str, dict]] = []
        self.clients_lock = threading.Lock()
        threading.Thread(target=self._pusher, daemon=True).start()

    def _pusher(self):
        last = time.monotonic()
        while True:
            time.sleep(self.TICK)
            now = time.monotonic()
            self.printer.tick(now - last)
            last = now
            msg = {"id": 0, "method": 6000, "result": self.printer.full()}
            with self.clients_lock:
                clients = [c for c in self.clients if c.registered]
            for c in clients:
                c.pub(f"elegoo/{SN}/api_status", msg)


class BrokerHandler(socketserver.BaseRequestHandler):
    registered = False

    def _read(self, n):
        out = b""
        while len(out) < n:
            c = self.request.recv(n - len(out))
            if not c:
                raise EOFError
            out += c
        return out

    def _packet(self):
        head = self._read(1)[0]
        mult, length = 1, 0
        while True:
            b = self._read(1)[0]
            length += (b & 0x7F) * mult
            if not b & 0x80:
                break
            mult *= 128
        return head, self._read(length)

    def pub(self, topic, obj):
        try:
            with self.wlock:
                self.request.sendall(_pkt(0x30, enc_str(topic) + json.dumps(obj).encode()))
        except OSError:
            pass

    def handle(self):
        srv, p = self.server, self.server.printer
        self.wlock = threading.Lock()
        try:
            while True:
                head, body = self._packet()
                kind = head >> 4
                if kind == 1:
                    flags, pos, fields = body[7], 10, []
                    while pos < len(body):
                        n = struct.unpack("!H", body[pos:pos + 2])[0]
                        fields.append(body[pos + 2:pos + 2 + n].decode())
                        pos += 2 + n
                    password = fields[2] if flags & 0x40 and len(fields) > 2 else None
                    rc = 0 if (len(fields) > 1 and fields[1] == "elegoo" and password == srv.code) else 5
                    self.request.sendall(_pkt(0x20, bytes([0, rc])))
                    if rc:
                        return
                    with srv.clients_lock:
                        srv.clients.add(self)
                elif kind == 8:
                    self.request.sendall(_pkt(0x90, body[:2] + b"\x00"))
                elif kind == 12:
                    self.request.sendall(_pkt(0xD0, b""))
                elif kind == 3:
                    tlen = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + tlen].decode()
                    msg = json.loads(body[2 + tlen:])
                    srv.published.append((topic, msg))
                    if topic == f"elegoo/{SN}/api_register":
                        self.registered = True
                        self.pub(f"elegoo/{SN}/{msg['request_id']}/register_response",
                                 {"client_id": msg["client_id"], "error": "ok"})
                    elif topic.endswith("/api_request"):
                        cid = topic.split("/")[2]
                        reply = f"elegoo/{SN}/{cid}/api_response"
                        if msg.get("type") == "PING":
                            self.pub(reply, {"type": "PONG"})
                            continue
                        method = msg.get("method")
                        if method == 1002:
                            result = p.full()
                        elif method == 1044:
                            result = {"error_code": 0, "file_list": FILES}
                        elif method == 2005:
                            result = {"error_code": 0, "canvas_info": {
                                "active_canvas_id": 0, "active_tray_id": 0, "auto_refill": False,
                                "canvas_list": [{"canvas_id": 0, "connected": 1, "tray_list": TRAYS}]}}
                        elif method == 1001:
                            result = {"error_code": 0, "software_version": {"ota_version": "02.02.00.03"}}
                        else:
                            result = p.command(method, msg.get("params") or {})
                        self.pub(reply, {"id": msg["id"], "method": method, "result": result})
                elif kind == 14:
                    return
        except (EOFError, OSError, ValueError):
            return
        finally:
            with srv.clients_lock:
                srv.clients.discard(self)


# Without Pillow there is no real picture: this has JPEG start and end markers only,
# which is enough for the relay and the tests but shows as a broken image in a browser.
PLAIN_JPEG = b"\xff\xd8" + b"\x00" * 64 + b"\xff\xd9"


def make_frame(printer: Printer, label: str, n: int) -> bytes:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return PLAIN_JPEG
    img = Image.new("RGB", (640, 360), (26, 28, 32))
    d = ImageDraw.Draw(img)
    d.rectangle([120, 250, 520, 262], fill=(70, 72, 78))           # plate
    with printer.lock:
        prog, printing = printer.progress, printer.status == 2
    if printing or prog:
        h = int(110 * prog / 100)
        d.rectangle([270, 250 - h, 370, 250], fill=(235, 160, 40))  # the part growing
        x = 270 + (n * 9) % 100
        d.rectangle([x - 14, 250 - h - 26, x + 14, 250 - h - 4], fill=(150, 155, 165))  # toolhead
    d.text((14, 12), f"{label}  {time.strftime('%H:%M:%S')}", fill=(210, 210, 210))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=60)
    return out.getvalue()


def camera_server(addr, printer: Printer, label: str = "FAKE PRINTER CAMERA", needs_switch: bool = True):
    class Cam(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            n = 0
            try:
                while True:
                    if needs_switch and not printer.camera_on:
                        time.sleep(0.5)     # connected but silent, like the real one
                        continue
                    frame = make_frame(printer, label, n)
                    n += 1
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(frame) + frame + b"\r\n")
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError:
                pass

    ThreadingHTTPServer.daemon_threads = True
    return ThreadingHTTPServer(addr, Cam)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--mqtt-port", type=int, default=18830)
    ap.add_argument("--camera-port", type=int, default=18080)
    ap.add_argument("--second-camera-port", type=int, default=18081)
    args = ap.parse_args()
    printer = Printer()
    broker = Broker(("127.0.0.1", args.mqtt_port), printer)
    cam = camera_server(("127.0.0.1", args.camera_port), printer)
    cam2 = camera_server(("127.0.0.1", args.second_camera_port), printer, "FAKE ROOM CAMERA", needs_switch=False)
    for s in (cam, cam2):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print(f"fake printer: serial {SN}, access code '{CODE}', MQTT 127.0.0.1:{args.mqtt_port}, "
          f"cameras :{args.camera_port} and :{args.second_camera_port}", flush=True)
    try:
        broker.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
