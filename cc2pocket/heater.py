"""Optional: a BIQU Panda Breath chamber heater next to the printer.

Reads whether it is on, and can switch it OFF. There is no code here that switches
it on. The heater's first message also holds its Wi-Fi settings, so only the two
values below are ever taken out of it and nothing is logged.

Tiny WebSocket client, standard library only (text frames, no extensions).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
from urllib.parse import urlsplit


class HeaterError(Exception):
    pass


class _Ws:
    def __init__(self, url: str, timeout: float = 8.0):
        u = urlsplit(url)
        try:
            self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        except OSError as e:
            raise HeaterError(f"heater not reachable ({e.__class__.__name__})") from e
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {u.path or '/'} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        self.buf = b""
        while b"\r\n\r\n" not in self.buf:
            self._fill()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise HeaterError("heater refused the connection")

    def _fill(self) -> None:
        try:
            chunk = self.sock.recv(65536)
        except OSError as e:
            raise HeaterError("heater did not answer") from e
        if not chunk:
            raise HeaterError("heater closed the connection")
        self.buf += chunk

    def _take(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_text(self) -> str:
        parts = b""
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._take(8))[0]
            data = self._take(n)
            op = b0 & 0x0F
            if op == 8:
                raise HeaterError("heater closed the connection")
            if op in (0, 1):
                parts += data
                if b0 & 0x80:
                    return parts.decode("utf-8", "replace")

    def send_text(self, text: str) -> None:
        data, mask = text.encode(), os.urandom(4)
        n = len(data)
        head = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack("!H", n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def read_state(url: str) -> dict:
    """{'on': bool|None, 'target': int|None, 'chamber': number|None}"""
    ws = _Ws(url)
    out = {"on": None, "target": None, "chamber": None}
    try:
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and (out["on"] is None or out["chamber"] is None):
            try:
                s = json.loads(ws.recv_text()).get("settings") or {}
            except ValueError:
                continue
            if "work_on" in s:
                out["on"] = bool(s["work_on"])
            if "set_temp" in s:
                out["target"] = s["set_temp"]
            if "warehouse_temper" in s:
                out["chamber"] = s["warehouse_temper"]
    except HeaterError:
        if out["on"] is None:
            raise
    finally:
        ws.close()
    return out


def switch_off(url: str) -> bool:
    """Send the off command, then reconnect to check (the unit sends no confirmation)."""
    ws = _Ws(url)
    try:
        ws.recv_text()
        ws.send_text(json.dumps({"settings": {"work_on": False}}))
        time.sleep(0.8)
    finally:
        ws.close()
    time.sleep(0.5)
    return read_state(url)["on"] is False
