"""Minimal MQTT 3.1.1 client (QoS 0 publish, QoS 0 subscribe). Standard library only.

One thread reads (next_message), any thread may send: sends are serialised by a lock.
"""
from __future__ import annotations

import socket
import struct
import threading
import time

CONNACK_TEXT = {
    1: "unacceptable protocol version",
    2: "client id rejected",
    3: "broker unavailable",
    4: "bad user name or password",
    5: "not authorised (missing or wrong access code)",
}


class MqttError(Exception):
    pass


def enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def enc_str(s: str | bytes) -> bytes:
    b = s.encode() if isinstance(s, str) else s
    return struct.pack("!H", len(b)) + b


class MiniMqtt:
    def __init__(self, host: str, port: int, timeout: float = 6.0):
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise MqttError(f"cannot reach the printer at {host}:{port} ({e.__class__.__name__})") from e
        self.sock.settimeout(timeout)
        self._buf = b""
        self._pid = 0
        self._send_lock = threading.Lock()

    def _send(self, ptype: int, body: bytes) -> None:
        with self._send_lock:
            self.sock.sendall(bytes([ptype]) + enc_len(len(body)) + body)

    def _parse(self) -> tuple[int, bytes] | None:
        """One whole packet from the buffer, or None if it is not all there yet."""
        buf = self._buf
        if len(buf) < 2:
            return None
        mult, length, i = 1, 0, 1
        while True:
            if i >= len(buf):
                return None
            b = buf[i]
            i += 1
            length += (b & 0x7F) * mult
            if not b & 0x80:
                break
            mult *= 128
        if len(buf) < i + length:
            return None
        self._buf = buf[i + length:]
        return buf[0], buf[i:i + length]

    def _read_packet(self) -> tuple[int, bytes]:
        """Blocks up to the socket timeout. A timeout leaves partial bytes buffered."""
        while True:
            pkt = self._parse()
            if pkt is not None:
                return pkt
            chunk = self.sock.recv(65536)
            if not chunk:
                raise MqttError("printer closed the connection")
            self._buf += chunk

    def connect(self, client_id: str, username: str, password: str | None, keepalive: int = 60) -> int:
        flags = 0x02 | 0x80  # clean session + user name
        payload = enc_str(client_id) + enc_str(username)
        if password is not None:
            flags |= 0x40
            payload += enc_str(password)
        var = enc_str("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive)
        self._send(0x10, var + payload)
        head, body = self._read_packet()
        if head >> 4 != 2 or len(body) < 2:
            raise MqttError("unexpected reply to MQTT CONNECT")
        return body[1]

    def subscribe(self, topic: str) -> None:
        self._pid = self._pid % 65535 + 1
        self._send(0x82, struct.pack("!H", self._pid) + enc_str(topic) + b"\x00")

    def publish(self, topic: str, payload: bytes) -> None:
        self._send(0x30, enc_str(topic) + payload)

    def ping(self) -> None:
        self._send(0xC0, b"")

    def next_message(self, wait: float) -> tuple[str, bytes] | None:
        """Next PUBLISH as (topic, payload), or None after `wait` seconds of nothing.

        A timeout in the middle of a packet keeps the partial bytes in the buffer, so
        the next call carries on where this one stopped.
        """
        deadline = time.monotonic() + wait
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(left)
            try:
                head, body = self._read_packet()
            except (socket.timeout, TimeoutError):
                return None
            if head >> 4 != 3:
                continue  # SUBACK, PINGRESP
            qos = (head >> 1) & 0x03
            tlen = struct.unpack("!H", body[:2])[0]
            topic = body[2:2 + tlen].decode("utf-8", "replace")
            pos = 2 + tlen
            if qos:
                pid = body[pos:pos + 2]
                pos += 2
                if qos == 1:
                    self._send(0x40, pid)
            return topic, body[pos:]

    def close(self) -> None:
        try:
            self._send(0xE0, b"")
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
