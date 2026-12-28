"""Link to an Elegoo Centauri Carbon 2 over its own MQTT broker (port 1883).

The link is opened when somebody looks at the page and closed again after IDLE_CLOSE
seconds without a viewer, so it does not hold one of the printer's few client slots
for nothing.

Safety: `call()` refuses every method that is not in METHODS. Temperatures, axes,
fans, files and firmware are not in that list and cannot be reached from the web page.
"""
from __future__ import annotations

import json
import random
import threading
import time

from .mqtt import CONNACK_TEXT, MiniMqtt, MqttError

MQTT_PORT = 1883
IDLE_CLOSE = 90        # seconds without a viewer before the link is closed
HEARTBEAT = 10         # seconds between PINGs (the printer drops silent clients at 65 s)
RESYNC = 60            # seconds between full status requests
MIN_GAP = 1.2          # seconds between requests: the printer drops rapid-fire ones

GET_ATTRIBUTES, GET_STATUS = 1001, 1002
START, PAUSE, STOP, RESUME = 1020, 1021, 1022, 1023
VIDEO, FILE_LIST, CANVAS = 1042, 1044, 2005
METHODS = {GET_ATTRIBUTES, GET_STATUS, START, PAUSE, STOP, RESUME, VIDEO, FILE_LIST, CANVAS}

MACHINE_STATUS = {
    0: "Starting up", 1: "Idle", 2: "Printing", 3: "Filament change", 4: "Filament change",
    5: "Auto levelling", 6: "PID calibration", 7: "Resonance test", 8: "Self check",
    9: "Firmware update", 10: "Homing", 11: "File transfer", 12: "Making timelapse",
    13: "Extruder operation", 14: "Emergency stop", 15: "Power loss recovery",
}
PRINT_SUB_STATUS = {
    1045: "heating nozzle", 1096: "heating nozzle", 1405: "heating bed", 1906: "heating bed",
    2075: "printing", 2077: "finished", 2401: "resuming", 2402: "printing",
    2501: "pausing", 2502: "paused", 2505: "paused", 2503: "stopping", 2504: "stopped",
    2801: "homing", 2802: "homed", 2901: "levelling", 2902: "levelled",
}
REPLY_ERRORS = {
    109: "filament run out", 1000: "access code refused", 1003: "bad parameter",
    1009: "printer is busy", 1010: "nothing is printing", 1021: "file not found on the printer",
    1026: "printer asks for bed levelling first",
}


class PrinterError(Exception):
    """Something the person at the phone should read."""


def deep_merge(base: dict, update: dict) -> dict:
    for k, v in update.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def phase(status: dict) -> str:
    """One word the page and the guards agree on."""
    ms = status.get("machine_status") or {}
    code, sub = ms.get("status"), ms.get("sub_status")
    if code is None:
        return "unknown"
    if code == 1:
        return "idle"
    if code == 2:
        detail = PRINT_SUB_STATUS.get(sub, "")
        if detail in ("paused", "pausing", "resuming", "stopping"):
            return detail
        if detail in ("finished", "stopped"):
            return "idle"
        return "printing"
    return "busy"


def describe(status: dict) -> str:
    ms = status.get("machine_status") or {}
    code, sub = ms.get("status"), ms.get("sub_status")
    if code is None:
        return "No status yet"
    name = MACHINE_STATUS.get(code, f"Status {code}")
    if code == 2:
        detail = PRINT_SUB_STATUS.get(sub)
        if detail and detail != "printing":
            return detail.capitalize()
    return name


class Bridge:
    def __init__(self, host: str, sn: str, code: str | None, port: int = MQTT_PORT, log=print):
        self.host, self.port, self.sn, self._code, self.log = host, port, sn, code, log
        self.status: dict = {}
        self.canvas: dict = {}
        self.attributes: dict = {}
        self.last_heard = 0.0       # wall clock of the last message from the printer
        self.link_error = "not connected yet"
        self._lock = threading.Lock()         # guards status/canvas/_waiting
        self._call_lock = threading.Lock()    # one request at a time
        self._last_call = 0.0
        self._waiting: dict[int, tuple[threading.Event, list]] = {}
        self._next_id = 1
        self._mqtt: MiniMqtt | None = None
        self._ready = threading.Event()       # connected and registered
        self._last_touch = 0.0
        self._thread: threading.Thread | None = None
        self._stop = False
        self.client_id = ""

    # ---- lifecycle -------------------------------------------------------
    def touch(self) -> None:
        """Somebody is looking: keep the link open (or open it)."""
        self._last_touch = time.monotonic()
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="cc2-bridge", daemon=True)
                self._thread.start()

    def shutdown(self) -> None:
        self._stop = True
        if self._mqtt:
            self._mqtt.close()

    def connected(self) -> bool:
        return self._ready.is_set()

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop and time.monotonic() - self._last_touch < IDLE_CLOSE:
            try:
                self._session()
                backoff = 2.0
            except (MqttError, OSError) as e:
                self.link_error = str(e)
                self.log(f"printer link: {e}")
            finally:
                self._ready.clear()
                if self._mqtt:
                    self._mqtt.close()
                    self._mqtt = None
                self._fail_waiters()
            if self._stop or time.monotonic() - self._last_touch >= IDLE_CLOSE:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
        if not self.link_error:
            self.link_error = "link closed (nobody watching)"

    def _session(self) -> None:
        self.client_id = "1_PC_%04d" % random.randint(1000, 9999)
        m = MiniMqtt(self.host, self.port)
        self._mqtt = m
        rc = m.connect(self.client_id, "elegoo", self._code or "123456")
        if rc:
            raise MqttError(f"printer refused the login ({CONNACK_TEXT.get(rc, rc)})")
        m.subscribe(f"elegoo/{self.sn}/#")
        request_id = f"{self.client_id}_req"
        m.publish(f"elegoo/{self.sn}/api_register",
                  json.dumps({"client_id": self.client_id, "request_id": request_id}).encode())
        deadline = time.monotonic() + 8
        registered = False
        while time.monotonic() < deadline and not registered:
            got = m.next_message(0.5)
            if got is None:
                continue
            topic, payload = got
            if topic.endswith("/register_response"):
                reply = _json(payload)
                if reply.get("client_id") == self.client_id:
                    if reply.get("error") != "ok":
                        raise MqttError(f"printer refused registration ({reply.get('error')})")
                    registered = True
            else:
                self._handle(topic, payload)
        if not registered:
            raise MqttError("no answer to registration (wrong serial number, or all client slots in use)")
        self.link_error = ""
        self._ready.set()
        self.log("printer link: connected")
        threading.Thread(target=self._prime, daemon=True).start()

        last_ping = last_sync = time.monotonic()
        while not self._stop:
            now = time.monotonic()
            if now - self._last_touch >= IDLE_CLOSE:
                self.log("printer link: closing, nobody watching")
                self.link_error = "link closed (nobody watching)"
                return
            if now - last_ping >= HEARTBEAT:
                m.publish(f"elegoo/{self.sn}/{self.client_id}/api_request", b'{"type":"PING"}')
                m.ping()
                last_ping = now
            if now - last_sync >= RESYNC:
                last_sync = now
                threading.Thread(target=self._prime, daemon=True).start()
            got = m.next_message(1.0)
            if got is not None:
                self._handle(*got)
            if self.last_heard and time.time() - self.last_heard > 65:
                raise MqttError("printer went silent")

    def _prime(self) -> None:
        for method in (GET_STATUS, CANVAS):
            try:
                self.call(method, {}, timeout=6)
            except PrinterError:
                pass

    # ---- messages --------------------------------------------------------
    def _handle(self, topic: str, payload: bytes) -> None:
        msg = _json(payload)
        if not msg:
            return
        self.last_heard = time.time()
        method, result = msg.get("method"), msg.get("result")
        with self._lock:
            if isinstance(result, dict):
                if method in (6000, GET_STATUS):
                    deep_merge(self.status, result)
                    if isinstance(result.get("canvas_info"), dict):
                        self.canvas = self.status["canvas_info"]
                elif method == CANVAS and isinstance(result.get("canvas_info"), dict):
                    self.canvas = result["canvas_info"]
                elif method in (GET_ATTRIBUTES, 6008):
                    deep_merge(self.attributes, result)
            waiter = None
            if topic.endswith(f"/{self.client_id}/api_response") and "id" in msg:
                waiter = self._waiting.pop(msg["id"], None)
        if waiter:
            waiter[1].append(msg)
            waiter[0].set()

    def _fail_waiters(self) -> None:
        with self._lock:
            waiting, self._waiting = self._waiting, {}
        for ev, _ in waiting.values():
            ev.set()

    def call(self, method: int, params: dict | None = None, timeout: float = 10.0) -> dict:
        """Send one request and return its `result`. Raises PrinterError with plain words."""
        if method not in METHODS:
            raise PermissionError(f"method {method} is not allowed")
        self.touch()
        if not self._ready.wait(12):
            raise PrinterError(f"No link to the printer: {self.link_error or 'still connecting'}")
        with self._call_lock:
            gap = MIN_GAP - (time.monotonic() - self._last_call)
            if gap > 0:
                time.sleep(gap)
            m = self._mqtt
            if m is None or not self._ready.is_set():
                raise PrinterError("Link to the printer dropped, try again")
            ev, box = threading.Event(), []
            with self._lock:
                req_id = self._next_id
                self._next_id += 1
                self._waiting[req_id] = (ev, box)
            body = json.dumps({"id": req_id, "method": method, "params": params or {}}).encode()
            try:
                m.publish(f"elegoo/{self.sn}/{self.client_id}/api_request", body)
            except OSError as e:
                raise PrinterError("Link to the printer dropped, try again") from e
            finally:
                self._last_call = time.monotonic()
            ev.wait(timeout)
            with self._lock:
                self._waiting.pop(req_id, None)
        if not box:
            raise PrinterError("The printer did not answer in time")
        result = box[0].get("result")
        if not isinstance(result, dict):
            return {}
        err = result.get("error_code", 0)
        if err:
            raise PrinterError(f"The printer said no: {REPLY_ERRORS.get(err, 'error')} (code {err})")
        return result

    def snapshot(self) -> tuple[dict, dict]:
        with self._lock:
            return json.loads(json.dumps(self.status)), json.loads(json.dumps(self.canvas))


def _json(payload: bytes) -> dict:
    try:
        msg = json.loads(payload)
    except ValueError:
        return {}
    return msg if isinstance(msg, dict) else {}


def start_params(filename: str, tray: int, plate: str, canvas_id: int = 0) -> dict:
    """The shape ElegooSlicer sends for a CANVAS print. Bed levelling is always off here:
    run it from the touchscreen when it is needed."""
    return {"filename": filename, "storage_media": "local",
            "config": {"delay_video": False, "printer_check": False, "print_layout": plate,
                       "bedlevel_force": False,
                       "slot_map": [{"t": 0, "canvas_id": int(canvas_id), "tray_id": int(tray)}]}}
