"""Relay an MJPEG camera to several viewers over one upstream connection.

The upstream is opened when the first viewer joins and closed when the last one
leaves, so an idle page costs no data. The relay keeps at most `fps` frames a second;
each viewer then takes them at its own, possibly lower, rate (see server._stream).
"""
from __future__ import annotations

import collections
import http.client
import socket
import threading
import time
from urllib.parse import urlsplit


class Relay:
    def __init__(self, url, fps: float = 3.0, before_open=None, name: str = "camera"):
        # `url` may be a list of addresses to try in turn; the one that gives a picture is kept.
        self.urls = [url] if isinstance(url, str) else list(url)
        self.url = self.urls[0]
        self.fps, self.before_open, self.name = fps, before_open, name
        self.cond = threading.Condition()
        self.frame: bytes | None = None
        self.seq = 0
        self.viewers = 0
        self.error = ""
        self._gen = 0   # bumped when the reader should stop
        self._sent: collections.deque = collections.deque(maxlen=400)   # (time, bytes) per frame sent on

    def count(self, size: int) -> None:
        """Note one frame of `size` bytes sent to a viewer."""
        self._sent.append((time.monotonic(), size))

    def usage(self, window: float = 5.0) -> tuple[float, int]:
        """(frames a second, kilobytes a second) sent to all viewers lately."""
        cut = time.monotonic() - window
        recent = [n for t, n in list(self._sent) if t >= cut]
        return round(len(recent) / window, 1), round(sum(recent) / window / 1000)

    def join(self) -> None:
        with self.cond:
            self.viewers += 1
            if self.viewers == 1:
                self._gen += 1
                self.error = ""
                threading.Thread(target=self._read, args=(self._gen,), daemon=True,
                                 name=f"relay-{self.name}").start()

    def leave(self) -> None:
        with self.cond:
            self.viewers -= 1
            if self.viewers == 0:
                self._gen += 1
                self.cond.notify_all()

    def _alive(self, gen: int) -> bool:
        return gen == self._gen

    def _read(self, gen: int) -> None:
        tries, got = 0, True
        while self._alive(gen) and tries < max(3, len(self.urls)):
            tries += 1
            if not got and len(self.urls) > 1:   # no picture from this address: try the next one
                self.url = self.urls[(self.urls.index(self.url) + 1) % len(self.urls)]
            got = False
            u = urlsplit(self.url)
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            if self.before_open:
                try:
                    self.before_open()
                except Exception as e:  # the stream may still be on already
                    self.error = str(e)
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=10)
            try:
                conn.request("GET", path, headers={"Connection": "close"})
                resp = conn.getresponse()
                if resp.status != 200:
                    raise OSError(f"HTTP {resp.status}")
                buf, last = b"", 0.0
                while self._alive(gen):
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    buf += chunk
                    while True:
                        start = buf.find(b"\xff\xd8")
                        end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                        if end < 0:
                            break
                        frame, buf = buf[start:end + 2], buf[end + 2:]
                        now = time.monotonic()
                        if now - last >= 1.0 / self.fps:
                            last = now
                            tries, got = 0, True
                            with self.cond:
                                self.frame, self.error = frame, ""
                                self.seq += 1
                                self.cond.notify_all()
                    if len(buf) > 4_000_000:
                        buf = b""
                if self._alive(gen):
                    self.error = "camera stream ended"
            except (OSError, http.client.HTTPException) as e:
                self.error = ("camera sent no picture" if isinstance(e, (socket.timeout, TimeoutError))
                              else f"camera not reachable ({e.__class__.__name__})")
            finally:
                try:
                    if conn.sock:
                        conn.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()
            if self._alive(gen):
                time.sleep(1.5)
        with self.cond:
            self.cond.notify_all()

    def next_frame(self, last_seq: int, timeout: float = 15.0) -> tuple[bytes | None, int]:
        with self.cond:
            if not self.cond.wait_for(lambda: self.seq != last_seq, timeout):
                return None, last_seq
            return self.frame, self.seq

    def still(self, timeout: float = 15.0) -> bytes | None:
        """One fresh frame (joins and leaves by itself)."""
        self.join()
        try:
            frame, _ = self.next_frame(self.seq, timeout)
            return frame
        finally:
            self.leave()
