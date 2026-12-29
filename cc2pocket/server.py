"""cc2-pocket: a small web page for an Elegoo Centauri Carbon 2, meant for a phone.

    python -m cc2pocket --config ~/.config/cc2-pocket/config.json

Standard library only. Put it on a private network (for example a Tailscale address):
there is no login, and the page can start, pause and stop prints.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import heater as heater_mod
from .cameras import Relay
from .errors import explain
from .printer import (CANVAS, FILE_LIST, PAUSE, RESUME, START, STOP, VIDEO, Bridge, PrinterError,
                      describe, phase, start_params)

WEB = Path(__file__).parent / "web"
MAX_VIEW_SECONDS = 600
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}


class App:
    def __init__(self, cfg: dict, code: str | None, log=print):
        self.cfg, self.log = cfg, log
        self.name = cfg.get("name") or "Centauri Carbon 2"
        self.bridge = Bridge(cfg["host"], cfg["sn"], code, int(cfg.get("mqtt_port", 1883)), log=log)
        self.fps = max(0.5, float(cfg.get("camera_fps", 3)))                 # "Normal"
        self.max_fps = max(self.fps, float(cfg.get("camera_max_fps", 8)))    # "Smooth"
        # Other projects report the stream at different paths on different firmware.
        cam_url = cfg.get("printer_camera_url") or [
            f"http://{cfg['host']}:8080{p}" for p in ("/?action=stream", "/mjpeg", "/")]
        self.cams = {"printer": Relay(cam_url, self.max_fps, self._camera_on, "printer")}
        if cfg.get("second_camera_url"):
            self.cams["second"] = Relay(cfg["second_camera_url"], self.max_fps, None, "second")
        self.second_name = cfg.get("second_camera_name") or "Room"
        self.heater_url = cfg.get("heater_ws_url")
        self._heater = {"at": -1e9, "state": None, "error": "", "busy": False}
        self._heater_lock = threading.Lock()
        self.files_cache = {"at": -1e9, "files": []}
        self.action_log = Path(os.path.expanduser(cfg.get("action_log", "~/.local/state/cc2-pocket/actions.log")))

    # ---- helpers ---------------------------------------------------------
    def _camera_on(self) -> None:
        if self.cfg.get("send_camera_enable", True):
            self.bridge.call(VIDEO, {"enable": True}, timeout=6)

    def record(self, action: str, detail: str, ok: bool, who: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{who}\t{action}\t{'ok' if ok else 'FAILED'}\t{detail}"
        self.log(line)
        try:
            self.action_log.parent.mkdir(parents=True, exist_ok=True)
            with self.action_log.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def heater_state(self) -> dict | None:
        """Last known heater state. Refreshed in the background so the page never waits."""
        if not self.heater_url:
            return None
        with self._heater_lock:
            if time.monotonic() - self._heater["at"] > 30 and not self._heater.get("busy"):
                self._heater["busy"] = True
                threading.Thread(target=self._heater_refresh, daemon=True).start()
            st = dict(self._heater["state"] or {})
            st["error"] = self._heater["error"]
            return st

    def _heater_refresh(self) -> None:
        try:
            state, error = heater_mod.read_state(self.heater_url), ""
        except heater_mod.HeaterError as e:
            state, error = None, str(e)
        with self._heater_lock:
            self._heater.update(state=state, error=error, at=time.monotonic(), busy=False)

    # ---- API -------------------------------------------------------------
    def state(self) -> dict:
        b = self.bridge
        b.touch()
        status, canvas = b.snapshot()
        ms, ps = status.get("machine_status") or {}, status.get("print_status") or {}
        ph = phase(status)
        active = ph not in ("idle", "unknown", "busy")
        trays = []
        for unit in canvas.get("canvas_list") or []:
            if not unit.get("connected", 1):
                continue
            for t in unit.get("tray_list") or []:
                trays.append({"canvas": unit.get("canvas_id", 0), "tray": t.get("tray_id"),
                              "type": t.get("filament_type") or "", "name": t.get("filament_name") or "",
                              "brand": t.get("brand") or "", "color": t.get("filament_color") or "",
                              "loaded": bool(t.get("status")), "active": t.get("status") == 2})
        errors = [{"code": c, "text": explain(c)} for c in ms.get("exception_status") or []]
        left = ps.get("remaining_time_sec")
        out = {
            "name": self.name,
            "link": {"connected": b.connected(), "error": b.link_error,
                     "age": round(time.time() - b.last_heard, 1) if b.last_heard else None},
            "phase": ph, "text": describe(status),
            "job": {"file": ps.get("filename") or "",
                    "progress": ps.get("progress", ms.get("progress")),
                    "layer": ps.get("current_layer"), "layers": ps.get("total_layer"),
                    "elapsed": ps.get("print_duration"), "left": left,
                    "done_at": int(time.time() + left) if (ph == "printing" and left) else None}
            if (active or ps.get("filename")) else None,
            "temps": {"nozzle": _temp(status.get("extruder")), "bed": _temp(status.get("heater_bed")),
                      "chamber": _temp(status.get("ztemperature_sensor"))},
            "errors": errors, "trays": trays,
            "can": {"pause": ph == "printing", "resume": ph == "paused",
                    "stop": ph in ("printing", "paused", "pausing", "resuming"),
                    "start": ph == "idle" and b.connected()},
            "cameras": [dict(id=cid, name="Printer" if cid == "printer" else self.second_name,
                             **dict(zip(("fps", "kb"), cam.usage())))
                        for cid, cam in self.cams.items()],
            "heater": self.heater_state(),
            "now": int(time.time()),
        }
        return out

    def files(self) -> list:
        if time.monotonic() - self.files_cache["at"] > 20:
            r = self.bridge.call(FILE_LIST, {"storage_media": "local", "path": "/"})
            files = [{"name": f.get("filename"), "size": f.get("size"), "time": f.get("print_time"),
                      "grams": f.get("total_filament_used"), "layers": f.get("layer"),
                      "created": f.get("create_time"),
                      "colors": [c.get("color") for c in f.get("color_map") or []],
                      "materials": [c.get("name") for c in f.get("color_map") or []]}
                     for f in r.get("file_list") or []
                     if f.get("type", "file") == "file" and str(f.get("filename", "")).lower().endswith(".gcode")]
            files.sort(key=lambda f: f.get("created") or 0, reverse=True)
            self.files_cache = {"at": time.monotonic(), "files": files}
        return self.files_cache["files"]

    def _fresh_phase(self) -> str:
        self.bridge.call(1002, {}, timeout=8)
        return phase(self.bridge.snapshot()[0])

    def action(self, name: str, body: dict, who: str) -> dict:
        try:
            detail = self._action(name, body)
        except (PrinterError, heater_mod.HeaterError) as e:
            self.record(name, str(e), False, who)
            raise
        self.record(name, detail, True, who)
        return {"ok": True, "detail": detail}

    def _action(self, name: str, body: dict) -> str:
        b = self.bridge
        if name == "heater_off":
            if not self.heater_url:
                raise PrinterError("No heater is set up")
            ok = heater_mod.switch_off(self.heater_url)
            self._heater["at"] = -1e9
            if not ok:
                raise PrinterError("Sent off, but the heater still reports on. Check it")
            return "heater off"
        ph = self._fresh_phase()
        if name == "pause":
            if ph != "printing":
                raise PrinterError(f"Nothing to pause: the printer is {ph}")
            b.call(PAUSE)
            return "paused"
        if name == "resume":
            if ph != "paused":
                raise PrinterError(f"Nothing to resume: the printer is {ph}")
            b.call(RESUME)
            return "resumed"
        if name == "stop":
            if body.get("confirm") is not True:
                raise PrinterError("Stop needs a confirmation")
            if ph not in ("printing", "paused", "pausing", "resuming"):
                raise PrinterError(f"Nothing to stop: the printer is {ph}")
            b.call(STOP)
            return "stopped"
        if name == "start":
            filename, plate = str(body.get("file") or ""), str(body.get("plate") or "")
            if body.get("plate_checked") is not True:
                raise PrinterError("Confirm that the plate is empty and clean first")
            if plate not in ("A", "B"):
                raise PrinterError("Pick the plate side")
            if ph != "idle":
                raise PrinterError(f"Cannot start: the printer is {ph}")
            self.files_cache["at"] = -1e9
            if not any(f["name"] == filename for f in self.files()):
                raise PrinterError("That file is not on the printer")
            b.call(CANVAS, {}, timeout=8)
            _, canvas = b.snapshot()
            try:
                want = (int(body.get("canvas", 0)), int(body.get("tray")))
            except (TypeError, ValueError):
                raise PrinterError("Pick a filament slot") from None
            loaded = {(u.get("canvas_id", 0), t.get("tray_id")) for u in canvas.get("canvas_list") or []
                      for t in u.get("tray_list") or [] if t.get("status")}
            if want not in loaded:
                raise PrinterError("That CANVAS slot is empty or missing")
            b.call(START, start_params(filename, want[1], plate, want[0]), timeout=15)
            return f"started {filename}, slot {want[1] + 1}, side {plate}, levelling off"
        raise PrinterError("Unknown action")


def _temp(d) -> dict | None:
    if not isinstance(d, dict) or "temperature" not in d:
        return None
    return {"now": round(float(d["temperature"]), 1), "target": d.get("target") or 0}


class Handler(BaseHTTPRequestHandler):
    app: App = None  # set in serve()
    server_version = "cc2-pocket"

    def log_message(self, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        try:
            if path in STATIC:
                name, ctype = STATIC[path]
                body = (WEB / name).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/state":
                self._json(self.app.state())
            elif path == "/api/files":
                self._json({"files": self.app.files()})
            elif path.startswith("/cam/"):
                parts = path.split("/")
                cam = self.app.cams.get(parts[2]) if len(parts) > 2 else None
                if cam is None:
                    self.send_error(404)
                elif parts[-1] == "snap":
                    frame = cam.still()
                    if frame is None:
                        self._json({"error": cam.error or "no picture from the camera"}, 503)
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(frame)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(frame)
                else:
                    query = self.path.partition("?")[2]
                    quality = next((p[2:] for p in query.split("&") if p.startswith("q=")), "auto")
                    self._stream(cam, quality)
            else:
                self.send_error(404)
        except PrinterError as e:
            self._json({"error": str(e)}, 502)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _stream(self, cam: Relay, quality: str = "auto"):
        """Send frames at the viewer's rate. The picture itself is passed on untouched
        (no re-encoding: standard library only), so quality here means frames a second.

        saver = one frame every 2 s, normal = camera_fps, smooth = camera_max_fps.
        auto starts at normal and follows the link: when a frame takes long to hand to
        the network it slows down, when frames leave at once it speeds up again.
        """
        app = self.app
        low, auto_top = 0.5, min(app.max_fps, max(app.fps, 5.0))
        rate = {"saver": low, "smooth": app.max_fps}.get(quality, app.fps)
        try:   # a small send buffer keeps the delay short and makes a slow link show up as a slow write
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        except OSError:
            pass
        cam.join()
        try:
            seq = cam.seq
            frame, seq = cam.next_frame(seq)
            if frame is None:
                self._json({"error": cam.error or "no picture from the camera"}, 503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            deadline = time.monotonic() + MAX_VIEW_SECONDS
            while frame is not None and time.monotonic() < deadline:
                began = time.monotonic()
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame))
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                took = time.monotonic() - began
                cam.count(len(frame))
                if quality == "auto":
                    if took > 0.3:
                        rate = max(low, rate * 0.6)
                    elif took < 0.05:
                        rate = min(auto_top, rate * 1.15)
                wait = began + 1.0 / rate - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                frame, seq = cam.next_frame(seq)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            cam.leave()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/do/"):
            self.send_error(404)
            return
        # A page on another site cannot set this header without a CORS preflight, which
        # this server never answers. That keeps other web pages from pressing the buttons.
        if self.headers.get("X-CC2-Pocket") != "1" or "json" not in self.headers.get("Content-Type", ""):
            self._json({"error": "bad request"}, 403)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if 0 < n < 10_000 else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._json({"error": "bad request"}, 400)
            return
        try:
            self._json(self.app.action(path.rsplit("/", 1)[1], body, self.client_address[0]))
        except (PrinterError, heater_mod.HeaterError) as e:
            self._json({"ok": False, "error": str(e)}, 409)


def load(config_path: str) -> tuple[dict, str | None]:
    p = Path(config_path).expanduser()
    if not p.is_file():
        raise SystemExit(f"cc2-pocket: no config at {p} (copy config.example.json there)")
    cfg = json.loads(p.read_text(encoding="utf-8"))
    for key in ("host", "sn"):
        if not cfg.get(key):
            raise SystemExit(f"cc2-pocket: '{key}' is missing in {p}")
    code = os.environ.get("CC2_ACCESS_CODE", "").strip() or None
    code_file = Path(os.path.expanduser(cfg.get("access_code_file") or str(p.parent / "access-code")))
    if code is None and code_file.is_file():
        code = code_file.read_text(encoding="utf-8").strip() or None
    return cfg, code


def serve(cfg: dict, code: str | None) -> ThreadingHTTPServer:
    def log(*a):
        print(*a, flush=True)
    app = App(cfg, code, log)
    handler = type("BoundHandler", (Handler,), {"app": app})
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer((cfg.get("bind", "127.0.0.1"), int(cfg.get("port", 8090))), handler)
    srv.app = app
    return srv


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Phone page for an Elegoo Centauri Carbon 2.")
    ap.add_argument("--config", default="~/.config/cc2-pocket/config.json")
    args = ap.parse_args(argv)
    cfg, code = load(args.config)
    srv = serve(cfg, code)
    host, port = srv.server_address[:2]
    print(f"cc2-pocket on http://{host}:{port}/  (access code {'set' if code else 'not set'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.app.bridge.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
