"""Fast checks that need no Blender: who gets which frame, and who is let in."""
import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from farm import client, common, idle, jobs, manager, worker  # noqa: E402

GPU, CPU = {"kind": "OPTIX", "names": ["Card"]}, {"kind": "CPU", "names": []}


class Scheduling(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.farm = jobs.Farm(temp.name)
        self.now = 1000.0
        clock = mock.patch.object(jobs.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def job(self, last=3, **wishes):
        job = self.farm.add("film", "film.blend", 1, "0" * 64, "5.0", wishes)
        (self.farm.dir(job) / "frames").mkdir(parents=True)
        self.farm.checked(job, {"start": 1, "end": last, "step": 1, "fps": 24, "fps_base": 1})
        return job

    def beat(self, lid, task=None, card=GPU, blenders=("5.0",), usable=True):
        return self.farm.heard({"id": lid, "name": lid, "system": "x", "blenders": list(blenders),
                                "card": card, "usable": usable, "why": "", "task": task, "phase": ""})

    def take(self, lid):
        order = self.farm.take(lid)
        return order and order["frame"]

    def finish(self, job, frame, lid, seconds):
        self.farm.picture(job, frame).write_bytes(b"x")
        return self.farm.finished(job, frame, lid, seconds)

    def test_each_frame_is_lent_once(self):
        self.job()
        for lid in "abcd":
            self.beat(lid)
        self.assertEqual([self.take(x) for x in "abcd"], [1, 2, 3, None])

    def test_vanished_laptop_loses_its_frame(self):
        self.job(1)
        self.beat("a"), self.beat("b")
        self.assertEqual(self.take("a"), 1)
        self.assertIsNone(self.take("b"))
        self.now += jobs.AWAY_AFTER + 1
        self.beat("b")
        self.farm.tick()
        self.assertEqual(self.take("b"), 1)

    def test_owner_back_is_not_a_failure(self):
        job = self.job(1)
        self.beat("a")
        self.take("a")
        self.farm.returned(job["id"], 1, "a", None)
        self.assertEqual(job["frames"]["1"]["fails"], 0)
        self.assertEqual(self.take("a"), 1)

    def test_fast_laptop_rescues_a_slow_last_frame(self):
        job = self.job(4)
        self.beat("fast"), self.beat("slow", card=CPU)
        self.assertEqual(self.take("fast"), 1)
        self.assertEqual(self.take("slow"), 2)
        self.finish(job, 1, "fast", 10)
        self.finish(job, 2, "slow", 300)
        self.assertEqual(self.take("fast"), 3)
        self.assertEqual(self.take("slow"), 4)
        self.now += 10
        self.finish(job, 3, "fast", 10)
        self.assertEqual(self.take("fast"), 4)              # both try, the first one counts
        self.assertTrue(self.finish(job, 4, "fast", 10))
        self.assertTrue(self.beat("slow", [job["id"], 4], CPU)["drop"])
        self.assertFalse(self.finish(job, 4, "slow", 300))
        self.assertEqual(job["frames"]["4"]["by"], "fast")
        self.assertEqual(job["state"], "joining")

    def test_slow_laptop_does_not_repeat_a_fast_ones_frame(self):
        job = self.job(3)
        self.beat("fast"), self.beat("slow", card=CPU)
        self.take("fast"), self.take("slow")
        self.finish(job, 1, "fast", 10)
        self.finish(job, 2, "slow", 300)
        self.assertEqual(self.take("fast"), 3)
        self.now += 5
        self.assertIsNone(self.take("slow"))

    def test_single_picture_moves_to_the_graphics_card(self):
        self.job(1)
        self.beat("slow", card=CPU), self.beat("fast")
        self.assertEqual(self.take("slow"), 1)
        self.assertIsNone(self.take("fast"))
        self.now += 21
        self.assertEqual(self.take("fast"), 1)

    def test_broken_laptop_is_kept_off_and_others_finish(self):
        job = self.job(5)
        self.beat("bad"), self.beat("good")
        for _ in range(jobs.GIVE_UP_LAPTOP):
            self.farm.returned(job["id"], self.take("bad"), "bad", "out of memory")
        self.assertIsNone(self.take("bad"))
        for _ in range(5):
            self.finish(job, self.take("good"), "good", 1)
        self.assertEqual(job["state"], "joining")

    def test_only_laptop_fails_then_retry(self):
        job = self.job(5)
        self.beat("a")
        for _ in range(jobs.GIVE_UP_LAPTOP):
            self.farm.returned(job["id"], self.take("a"), "a", "no camera")
        self.assertIn("Every connected laptop failed", self.farm.stuck(job))
        self.farm.retry(job)
        self.assertEqual(self.take("a"), 1)

    def test_frame_that_fails_everywhere_is_reported(self):
        job = self.job(1)
        for lid in "abc":
            self.beat(lid)
            self.farm.returned(job["id"], self.take(lid), lid, "bad frame")
        self.assertEqual(job["state"], "failed")

    def test_blender_versions_must_match(self):
        job = self.job()
        self.assertFalse(self.beat("old", blenders=["4.2"])["work"])
        self.assertIsNone(self.take("old"))
        self.assertIn("needs Blender 5.0", self.farm.stuck(job))

    def test_pause_lets_the_frame_in_hand_finish(self):
        job = self.job()
        self.beat("a")
        self.take("a")
        job["state"] = "paused"
        self.assertFalse(self.beat("a", [job["id"], 1])["drop"])
        self.assertIsNone(self.take("a"))

    def test_lost_order_is_lent_again(self):
        self.job(1)
        self.beat("a")
        self.assertEqual(self.take("a"), 1)
        for _ in range(6):      # the laptop never heard about it and keeps saying it is free
            self.now += 3
            self.beat("a")
            self.farm.tick()
        self.assertEqual(self.take("a"), 1)

    def test_restart_keeps_finished_frames(self):
        job = self.job()
        self.beat("a")
        self.finish(job, self.take("a"), "a", 1)
        self.farm.save()
        again = jobs.Farm(self.farm.folder)
        self.assertEqual([f["state"] for f in again.jobs[job["id"]]["frames"].values()],
                         ["done", "todo", "todo"])
        # The manager stopped after storing pictures but before writing its list.
        for n in (2, 3):
            again.picture(job, n).write_bytes(b"x")
        self.assertEqual(jobs.Farm(self.farm.folder).jobs[job["id"]]["state"], "joining")
        for n in (1, 2, 3):
            again.picture(job, n).unlink()
        self.assertEqual(jobs.Farm(self.farm.folder).jobs[job["id"]]["frames"]["1"]["state"], "todo")


class Laptop(unittest.TestCase):
    """When the laptop app may use the laptop."""

    def setUp(self):
        self.w = worker.Worker(Path("."), None, "x", "x", {"5.0": ""}, CPU)
        self.now = {"idle_seconds": 0, "on_battery": False, "full_screen": False}
        for name in self.now:
            patch = mock.patch.object(idle, name, lambda name=name: self.now[name])
            patch.start()
            self.addCleanup(patch.stop)
        self.load = mock.Mock(busy=lambda: False)

    def look(self, **now):
        self.now.update(now)
        self.w.usable, why = self.w.look(self.load)
        return self.w.usable

    def test_waits_then_gives_way(self):
        self.assertFalse(self.look(idle_seconds=299))
        self.assertTrue(self.look(idle_seconds=301))
        self.w.task = [1, 1]
        self.assertTrue(self.look(idle_seconds=400))
        self.assertFalse(self.look(idle_seconds=0.5))
        self.w.task = None
        self.assertFalse(self.look(idle_seconds=60))

    def test_battery_film_pause_and_unknown(self):
        self.assertFalse(self.look(idle_seconds=999, on_battery=True))
        self.assertFalse(self.look(on_battery=False, full_screen=True))
        self.assertTrue(self.look(full_screen=False))
        self.assertFalse(self.look(idle_seconds=None))
        self.w.settings["mode"] = "always"
        self.assertTrue(self.look())
        self.w.settings["mode"] = "paused"
        self.assertFalse(self.look(idle_seconds=9999))

    def test_owner_rendering_something_else(self):
        self.load = mock.Mock(busy=lambda: True)
        self.assertFalse(self.look(idle_seconds=999))

    def test_real_readings(self):
        """The calls to this computer's own system work and give sensible answers."""
        seconds = idle._idle_seconds()
        if common.WINDOWS:
            self.assertIsNotNone(seconds)
        if seconds is not None:
            self.assertGreaterEqual(seconds, 0)
        self.assertIn(idle._on_battery(), (True, False))
        self.assertIn(idle._full_screen(), (True, False))
        first = idle._cpu_times()
        if first:
            time.sleep(0.3)
            second = idle._cpu_times()
            self.assertGreater(second[1], first[1])
            self.assertGreaterEqual(second[0], first[0])
        idle.keep_awake(True)
        idle.keep_awake(False)


class Door(unittest.TestCase):
    """The manager on the network."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.server = manager.Server(("127.0.0.1", 0), manager.Handler)
        self.port = self.server.server_address[1]
        self.boss = self.server.manager = manager.Manager(Path(temp.name), self.port, {"5.0": "blender"})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def client(self, key=None):
        return client.Client(f"127.0.0.1:{self.port}", key or self.boss.config["key"], self.boss.config["farm"])

    def web(self, method, path, body=None, headers=None):
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        link.request(method, path, body, headers or {})
        answer = link.getresponse()
        raw = answer.read()
        link.close()
        return answer, raw

    def cookie(self):
        answer, _ = self.web("POST", "/api/login", json.dumps({"password": self.boss.config["password"]}),
                             {"X-Farm": "1"})
        return {"Cookie": answer.getheader("Set-Cookie").split(";")[0], "X-Farm": "1"}

    def test_join_code(self):
        self.assertEqual(self.client().call("GET", "/api/w/hello")["protocol"], common.PROTOCOL)
        self.assertEqual(self.client(self.boss.config["key"].lower()).call("GET", "/api/w/hello")["protocol"], 1)
        with self.assertRaises(client.Refused):
            self.client("WRONG").call("GET", "/api/w/hello")

    def test_wrong_clock_is_forgiven(self):
        c = self.client()
        c.clock = -9999
        self.assertTrue(c.call("GET", "/api/w/hello"))

    def test_copied_request_is_refused(self):
        stamp, nonce, body = str(int(time.time())), "n" * 24, common.sha256(b"")
        headers = {"X-Time": stamp, "X-Nonce": nonce, "X-Body": body, "X-Sign": common.sign(
            self.boss.config["key"], "request", "GET", "/api/w/hello", stamp, nonce, body)}
        self.assertEqual(self.web("GET", "/api/w/hello", headers=headers)[0].status, 200)
        self.assertEqual(self.web("GET", "/api/w/hello", headers=headers)[0].status, 401)

    def test_changed_body_is_refused(self):
        stamp, nonce, body = str(int(time.time())), "m" * 24, common.sha256(b"{}")
        headers = {"X-Time": stamp, "X-Nonce": nonce, "X-Body": body, "X-Sign": common.sign(
            self.boss.config["key"], "request", "POST", "/api/w/take", stamp, nonce, body)}
        self.assertEqual(self.web("POST", "/api/w/take", b'{"id": "x"}', headers)[0].status, 400)

    def test_page_needs_password(self):
        self.assertEqual(self.web("GET", "/")[0].status, 200)
        for path in ("/api/state", "/api/join", "/api/laptop-app.zip", "/api/jobs/1/video"):
            self.assertEqual(self.web("GET", path)[0].status, 401, path)
        self.assertEqual(self.web("GET", "/api/state", headers=self.cookie())[0].status, 200)
        without = self.cookie()
        del without["X-Farm"]       # another site making the browser post here
        self.assertEqual(self.web("POST", "/api/jobs", b"x", without)[0].status, 403)

    def test_guessing_is_slowed_down(self):
        for _ in range(10):
            self.web("POST", "/api/login", b'{"password": "no"}', {"X-Farm": "1"})
        body = json.dumps({"password": self.boss.config["password"]})
        self.assertEqual(self.web("POST", "/api/login", body, {"X-Farm": "1"})[0].status, 429)

    def test_only_web_files_are_served(self):
        for path in ("/../run.py", "/%2e%2e/run.py", "/config.json", "/web/app.js"):
            self.assertEqual(self.web("GET", path)[0].status, 404, path)

    def test_uploads_are_checked(self):
        cookie = self.cookie()
        self.assertIn(b"not a Blender project", self.web("POST", "/api/jobs?name=a.blend", b"hello there", cookie)[1])
        two = io.BytesIO()
        with zipfile.ZipFile(two, "w") as z:
            z.writestr("a.blend", b"BLENDER"), z.writestr("b.blend", b"BLENDER")
        self.assertIn(b"exactly one", self.web("POST", "/api/jobs?name=a.zip", two.getvalue(), cookie)[1])
        self.assertIn(b"whole number", self.web("POST", "/api/jobs?name=a.blend&start=x", b"BLENDER", cookie)[1])
        self.assertEqual(list(self.boss.folder.glob("upload-*")), [])

    def test_zip_cannot_write_elsewhere(self):
        bad = self.boss.folder / "bad.zip"
        for name in ("../out.txt", "..\\out.txt", "/out.txt"):
            with zipfile.ZipFile(bad, "w") as z:
                z.writestr(name, b"x")
            with self.assertRaises(ValueError, msg=name):
                common.unpack_project(bad, "a.blend", self.boss.folder / "deep" / "target")

    def test_laptop_download_is_complete(self):
        _, raw = self.web("GET", "/api/laptop-app.zip", headers=self.cookie())
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            names = set(z.namelist())
            join = json.loads(z.read("laptop-render-farm/join.json"))
        self.assertEqual(join["key"], self.boss.config["key"])
        self.assertIn("laptop-render-farm/Start-Laptop.bat", names)
        self.assertNotIn("laptop-render-farm/farm/manager.py", names)

    def test_damaged_picture_is_refused(self):
        job = self.boss.farm.add("film", "film.blend", 1, "0" * 64, "5.0", {})
        (self.boss.farm.dir(job) / "frames").mkdir(parents=True)
        self.boss.farm.checked(job, {"start": 1, "end": 1, "step": 1})
        picture = self.boss.folder / "x.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"half a picture")
        with self.assertRaises(client.Refused):
            self.client().call("POST", f"/api/w/frame/{job['id']}/1/lap/1.0", file=picture)
        self.assertEqual(job["frames"]["1"]["state"], "todo")

    def test_finding_a_manager_that_moved(self):
        threading.Thread(target=self.boss.answer_lost_laptops, daemon=True).start()
        time.sleep(0.2)
        c = self.client()
        c.host = "192.0.2.77"
        found = c.find()
        if not found:
            self.skipTest("this network does not pass broadcasts")
        self.assertEqual(c.port, self.port)
        stranger = client.Client("192.0.2.77:%d" % self.port, "WRONG", self.boss.config["farm"])
        self.assertFalse(stranger.find())


if __name__ == "__main__":
    unittest.main()
