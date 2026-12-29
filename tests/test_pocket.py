"""End-to-end tests against the pretend printer in tools/fake_printer.py.

    python -m unittest discover -s tests -v
"""
import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cc2pocket import printer as printer_mod  # noqa: E402
from cc2pocket import server  # noqa: E402
from tools import fake_printer as fake  # noqa: E402

printer_mod.MIN_GAP = 0.05
fake.Printer.STEP = 0.2
fake.Broker.TICK = 0.1


class Rig:
    def __init__(self, code=fake.CODE):
        self.printer = fake.Printer()
        self.broker = fake.Broker(("127.0.0.1", 0), self.printer)
        self.cam = fake.camera_server(("127.0.0.1", 0), self.printer)
        self.cam2 = fake.camera_server(("127.0.0.1", 0), self.printer, "ROOM", needs_switch=False)
        cfg = {"name": "Test", "host": "127.0.0.1", "sn": fake.SN, "mqtt_port": self.broker.server_address[1],
               "printer_camera_url": f"http://127.0.0.1:{self.cam.server_address[1]}/",
               "second_camera_url": f"http://127.0.0.1:{self.cam2.server_address[1]}/stream",
               "bind": "127.0.0.1", "port": 0, "camera_fps": 20,
               "action_log": str(Path(__file__).parent / "_actions.log")}
        self.srv = server.serve(cfg, code)
        self.srv.app.log = lambda *a: None
        self.srv.app.bridge.log = lambda *a: None
        self.servers = [self.broker, self.cam, self.cam2, self.srv]
        for s in self.servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def get(self, path, raw=False):
        try:
            with urllib.request.urlopen(self.base + path, timeout=30) as r:
                data = r.read()
                return (r.status, data) if raw else (r.status, json.loads(data))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def post(self, name, body=None, headers=None):
        h = {"Content-Type": "application/json", "X-CC2-Pocket": "1"} if headers is None else headers
        req = urllib.request.Request(self.base + "/api/do/" + name, json.dumps(body or {}).encode(), h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def wait_phase(self, want, seconds=10):
        end = time.monotonic() + seconds
        st = {}
        while time.monotonic() < end:
            _, st = self.get("/api/state")
            if st.get("phase") == want:
                return st
            time.sleep(0.1)
        raise AssertionError(f"phase stayed {st.get('phase')!r}, wanted {want!r}")

    def close(self):
        self.srv.app.bridge.shutdown()
        for s in self.servers:
            s.shutdown()
            s.server_close()
        Path(__file__).parent.joinpath("_actions.log").unlink(missing_ok=True)


GOOD = {"file": fake.FILES[0]["filename"], "tray": 0, "canvas": 0, "plate": "B", "plate_checked": True}


class PocketTest(unittest.TestCase):
    def setUp(self):
        self.rig = Rig()
        self.addCleanup(self.rig.close)

    def test_state_files_and_trays(self):
        st = self.rig.wait_phase("idle")
        self.assertTrue(st["link"]["connected"])
        self.assertEqual(st["can"], {"pause": False, "resume": False, "stop": False, "start": True})
        end = time.monotonic() + 5
        while not st["trays"] and time.monotonic() < end:
            time.sleep(0.1)
            _, st = self.rig.get("/api/state")
        self.assertEqual([t["loaded"] for t in st["trays"]], [True, True, True, False])
        code, files = self.rig.get("/api/files")
        self.assertEqual(code, 200)
        self.assertEqual(len(files["files"]), 3)
        self.assertEqual(files["files"][0]["name"], fake.FILES[0]["filename"])

    def test_start_guards_then_full_cycle(self):
        r = self.rig
        r.wait_phase("idle")
        for bad, why in (({**GOOD, "plate_checked": False}, "plate"), ({**GOOD, "plate": "C"}, "side"),
                         ({**GOOD, "file": "nope.gcode"}, "not on the printer"), ({**GOOD, "tray": 3}, "empty"),
                         ({**GOOD, "tray": None}, "slot")):
            code, j = r.post("start", bad)
            self.assertEqual(code, 409, bad)
            self.assertIn(why, j["error"])
        self.assertEqual(r.printer.started, [])
        self.assertEqual(r.post("pause")[0], 409)
        self.assertEqual(r.post("stop", {"confirm": True})[0], 409)

        code, j = r.post("start", GOOD)
        self.assertEqual((code, j["ok"]), (200, True), j)
        self.assertEqual(r.printer.started, [{
            "filename": GOOD["file"], "storage_media": "local",
            "config": {"delay_video": False, "printer_check": False, "print_layout": "B", "bedlevel_force": False,
                       "slot_map": [{"t": 0, "canvas_id": 0, "tray_id": 0}]}}])
        st = r.wait_phase("printing")
        self.assertEqual(st["job"]["file"], GOOD["file"])
        self.assertEqual(r.post("start", GOOD)[0], 409)          # busy now

        self.assertEqual(r.post("resume")[0], 409)
        self.assertEqual(r.post("pause")[0], 200)
        st = r.wait_phase("paused")
        self.assertTrue(st["can"]["resume"])
        self.assertEqual(r.post("resume")[0], 200)
        r.wait_phase("printing")
        self.assertEqual(r.post("stop")[0], 409)                  # no confirmation
        self.assertEqual(r.post("stop", {"confirm": True})[0], 200)
        r.wait_phase("idle")

    def test_posts_from_other_pages_are_refused(self):
        r = self.rig
        r.wait_phase("idle")
        self.assertEqual(r.post("start", GOOD, headers={"Content-Type": "application/json"})[0], 403)
        self.assertEqual(r.post("start", GOOD, headers={"Content-Type": "text/plain", "X-CC2-Pocket": "1"})[0], 403)
        self.assertEqual(r.post("set_temperature", {"extruder": 300})[0], 409)
        self.assertEqual(r.printer.started, [])

    def test_only_listed_methods_can_be_sent(self):
        self.rig.wait_phase("idle")
        for method in (1026, 1027, 1028, 1029, 1030, 1043, 1047, 1057):
            with self.assertRaises(PermissionError):
                self.rig.srv.app.bridge.call(method, {})
        sent = {m.get("method") for _, m in self.rig.broker.published}
        self.assertTrue(sent <= printer_mod.METHODS | {None}, sent)

    def test_cameras(self):
        r = self.rig
        r.wait_phase("idle")
        self.assertFalse(r.printer.camera_on)
        code, data = r.get("/cam/printer/snap", raw=True)
        self.assertEqual(code, 200)
        self.assertTrue(data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"))
        self.assertTrue(r.printer.camera_on)                       # the page switched it on first
        code, data = r.get("/cam/second/snap", raw=True)
        self.assertEqual(code, 200)
        self.assertTrue(data.startswith(b"\xff\xd8"))
        with urllib.request.urlopen(r.base + "/cam/printer/stream", timeout=10) as resp:
            self.assertIn("multipart/x-mixed-replace", resp.headers["Content-Type"])
            self.assertIn(b"\xff\xd8", resp.read(4000))
        time.sleep(0.3)
        self.assertEqual(r.srv.app.cams["printer"].viewers, 0)     # upstream released

    def test_two_cameras_at_once_and_quality(self):
        r = self.rig
        r.wait_phase("idle")

        def frames(resp, seconds):
            end, data = time.monotonic() + seconds, b""
            while time.monotonic() < end:
                data += resp.read1(65536)
            return data.count(b"--frame")

        with urllib.request.urlopen(r.base + "/cam/printer/stream?q=saver", timeout=10) as slow, \
                urllib.request.urlopen(r.base + "/cam/second/stream?q=smooth", timeout=10) as fast:
            self.assertEqual(r.srv.app.cams["printer"].viewers, 1)
            self.assertEqual(r.srv.app.cams["second"].viewers, 1)
            n_fast = frames(fast, 2.0)
            n_slow = frames(slow, 0.5)
            self.assertGreaterEqual(n_fast, 4)          # smooth: several frames a second
            self.assertLessEqual(n_slow, 3)             # saver: one frame every two seconds
            cams = {c["id"]: c for c in r.get("/api/state")[1]["cameras"]}
            self.assertGreater(cams["second"]["kb"] + cams["second"]["fps"], 0)
        time.sleep(0.3)
        self.assertEqual(r.srv.app.cams["second"].viewers, 0)


class WrongCodeTest(unittest.TestCase):
    def test_wrong_access_code_is_reported(self):
        rig = Rig(code="wrong")
        self.addCleanup(rig.close)
        end = time.monotonic() + 8
        st = {}
        while time.monotonic() < end:
            _, st = rig.get("/api/state")
            if "refused" in st["link"]["error"]:
                break
            time.sleep(0.2)
        self.assertFalse(st["link"]["connected"])
        self.assertIn("refused the login", st["link"]["error"])
        self.assertFalse(st["can"]["start"])


if __name__ == "__main__":
    unittest.main()
