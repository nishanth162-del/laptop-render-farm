"""The whole farm on one computer, with real Blender: a manager and several laptop
apps, each told by a small file whether its pretend owner is using it.

Set FARM_BLENDER to the Blender to use if it is not in the usual place."""
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from farm.common import WINDOWS, find_blenders, newest, read_json, sha256_file, write_json  # noqa: E402

BLENDERS = find_blenders()


def blender_children(pid):
    """Blender processes started by a laptop app (Linux only)."""
    out = subprocess.run(["ps", "--ppid", str(pid), "-o", "pid="], capture_output=True, text=True).stdout
    return [int(x) for x in out.split()]


@unittest.skipUnless(BLENDERS, "Blender is not installed here")
class WholeFarm(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.running = []
        self.addCleanup(self.clean)
        with socket.create_server(("127.0.0.1", 0)) as s:
            self.port = s.getsockname()[1]
        self.start_manager()

    def clean(self):
        for process in self.running:
            if WINDOWS:     # an updated app runs as a child of the first one
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
            process.kill()
            process.wait()
        if os.environ.get("KEEP"):
            print("kept", self.folder)
        else:
            time.sleep(1)
            shutil.rmtree(self.folder, ignore_errors=True)

    def launch(self, *command, name, root=ROOT, cores=None, **env):
        out = open(self.folder / f"{name}.log", "ab")
        start = [sys.executable, str(root / "run.py")]
        if WINDOWS and root != ROOT and command[0] == "laptop":     # the way people start it
            start, command = ["cmd", "/c", str(root / "Start-Laptop.bat")], command[1:]
        process = subprocess.Popen([*start, *map(str, command)], stdout=out,
                                   stderr=out, stdin=subprocess.DEVNULL, env={**os.environ, **env})
        if cores:
            os.sched_setaffinity(process.pid, cores)
        out.close()
        self.running.append(process)
        return process

    def start_manager(self, root=ROOT, **env):
        self.manager = self.launch("manager", "--port", self.port, "--no-browser",
                                   "--folder", self.folder / "manager", name="manager", root=root, **env)
        self.wait(lambda: self.ask("GET", "/")[0] == 200, "the manager to start", 120)
        self.config = read_json(self.folder / "manager/config.json")
        link = http.client.HTTPConnection("127.0.0.1", self.port)
        link.request("POST", "/api/login", json.dumps({"password": self.config["password"]}), {"X-Farm": "1"})
        self.cookie = link.getresponse().getheader("Set-Cookie").split(";")[0]

    def ask(self, method, path, body=None):
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            link.request(method, path, body, {"X-Farm": "1", "Cookie": getattr(self, "cookie", "")})
            answer = link.getresponse()
            return answer.status, answer.read()
        except OSError:
            return 0, b""
        finally:
            link.close()

    def state(self):
        status, raw = self.ask("GET", "/api/state")
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def owner(self, name, **now):
        """Say what the pretend owner of a laptop is doing."""
        temp = self.folder / f"{name}.tmp"
        temp.write_text(json.dumps(now))
        os.replace(temp, self.folder / f"{name}.json")

    def laptop(self, name, idle=9999, measure=False, port=None, **more):
        self.owner(name, idle=idle)
        if not measure:     # the speed test takes a while, so most tests skip it
            write_json(self.folder / name / "speed.json", {f"CPU {newest(BLENDERS)}": 1.0})
        return self.launch("laptop", "--manager", f"127.0.0.1:{port or self.port}", "--key", self.config["key"],
                           "--name", name, "--home", self.folder / name, name=name,
                           FARM_FAKE_IDLE=str(self.folder / f"{name}.json"), **more)

    def post(self, path, data=b"{}"):
        status, raw = self.ask("POST", path, data if isinstance(data, bytes) else json.dumps(data))
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def wait(self, check, what, seconds=90):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            result = check()
            if result:
                return result
            time.sleep(0.1)
        logs = "\n".join(f"--- {p.name}\n{p.read_text(errors='replace')[-1500:]}"
                         for p in self.folder.glob("*.log"))
        self.fail(f"Waited {seconds} s for {what}.\n{logs}")

    def seen(self, name):
        return next((x for x in self.state()["laptops"] if x["name"] == name), None)

    def rendering(self, name):
        me = self.seen(name)
        return me and me["task"] and me["task"]["phase"] == "Rendering" and me["task"]["frame"] or None

    def scene(self, samples, special="plain"):
        self.script = self.folder / "script-ran"
        blend = self.folder / f"{special}.blend"
        subprocess.run([BLENDERS[newest(BLENDERS)], "--background", "--python", str(ROOT / "tests/make_scene.py"),
                        "--", str(blend), str(samples), str(self.script), special], check=True, capture_output=True)
        self.script.unlink(missing_ok=True)
        return blend

    def add(self, samples, query="", special="plain"):
        return self.post(f"/api/jobs?name=film.blend{query}", self.scene(samples, special).read_bytes())["id"]

    def job(self, jid):
        return next(j for j in self.state()["jobs"] if j["id"] == jid)

    def finished_well(self, jid, total, different=True):
        job = self.wait(lambda: (j := self.job(jid))["state"] in ("done", "failed", "broken") and j, "the job", 150)
        self.assertEqual((job["state"], job["done"], job["error"]), ("done", total, ""))
        status, video = self.ask("GET", f"/api/jobs/{jid}/video")
        self.assertEqual((status, video[4:8]), (200, b"ftyp"))
        frames = list((self.folder / f"manager/jobs/{jid}/frames").glob("*.png"))
        self.assertEqual(len(frames), total)
        if different:
            self.assertEqual(len({sha256_file(f) for f in frames}), total, "every frame shows something else")
        if shutil.which("ffprobe"):
            count = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                                    "stream=nb_read_frames", "-select_streams", "v", "-of", "csv=p=0",
                                    str(self.folder / f"manager/jobs/{jid}/video.mp4")],
                                   capture_output=True, text=True).stdout.strip()
            self.assertEqual(int(count.strip(",")), total)
        self.assertFalse(self.script.exists(), "a script inside the project ran without permission")
        return job

    def test_five_laptops_one_leaves_one_is_taken_back(self):
        """Two carry on, one is switched off mid-frame, one's owner returns
        mid-frame, and one is in use the whole time."""
        for name in ("steady1", "steady2"):
            self.laptop(name)
        self.laptop("returning")
        dropping = self.laptop("dropping")
        self.laptop("in-use", idle=3)
        self.wait(lambda: sum(x["online"] for x in self.state()["laptops"]) == 5, "five laptops", 120)
        jid = self.add(80 if WINDOWS else 400)      # GitHub's Windows computers are slow

        frame = self.wait(lambda: self.rendering("dropping"), "dropping to render")
        dropping.kill()     # like holding the power button
        lost = frame

        self.wait(lambda: self.rendering("returning"), "returning to render")
        self.owner("returning", idle=0)
        began = time.monotonic()
        self.wait(lambda: not self.seen("returning")["task"], "the laptop to be given back", 15)
        given_back = time.monotonic() - began
        self.assertLess(given_back, 8)
        self.assertEqual(self.seen("returning")["why"], "In use")

        job = self.finished_well(jid, 24)
        saved = self.wait(lambda: (s := read_json(self.folder / "manager/state.json")["jobs"][0])
                          ["state"] == "done" and s, "the list to be saved", 10)
        self.assertNotEqual(saved["frames"][str(lost)]["by"], self.seen("dropping")["id"])
        self.assertNotIn("in-use", job["shares"])
        self.assertGreater(job["shares"]["steady1"], 0)
        self.assertGreater(job["shares"]["steady2"], 0)
        print(f"\nframes by laptop: {job['shares']}; given back within {given_back:.1f} s (seen on the web page)")

    @unittest.skipIf(WINDOWS, "freezing a program needs Linux or macOS")
    def test_frozen_laptop_does_not_hold_up_the_job(self):
        freezing = self.laptop("freezing")
        self.laptop("steady")
        self.wait(lambda: sum(x["online"] for x in self.state()["laptops"]) == 2, "two laptops", 120)
        jid = self.add(200, "&start=1&end=8")
        self.wait(lambda: self.rendering("freezing"), "freezing to render")
        stuck = blender_children(freezing.pid)
        self.assertTrue(stuck)
        for pid in stuck:
            os.kill(pid, signal.SIGSTOP)
        self.finished_well(jid, 8)
        self.wait(lambda: not self.seen("freezing")["task"], "the frozen render to be dropped", 20)

    def test_manager_restart(self):
        """Closing and reopening the manager loses no finished frame."""
        self.laptop("steady")
        jid = self.add(200, "&start=1&end=10")
        self.wait(lambda: self.job(jid)["done"] >= 3, "three frames")
        time.sleep(3)
        before = self.job(jid)["done"]
        self.manager.kill()
        self.manager.wait()
        time.sleep(1)
        self.start_manager()
        self.assertGreaterEqual(self.job(jid)["done"], before)
        self.finished_well(jid, 10)

    def test_closing_the_app_closes_blender(self):
        app = self.laptop("closing")
        self.add(3000, "&start=1&end=2")
        self.wait(lambda: self.rendering("closing"), "closing to render")
        log = self.folder / "closing/blender.log"
        app.kill()
        app.wait()
        if WINDOWS:
            time.sleep(2)
            log.unlink()        # Windows refuses this while Blender still has it open
        else:
            self.wait(lambda: subprocess.run(["pgrep", "-f", str(self.folder / "closing/projects")],
                                             capture_output=True).returncode, "Blender to close", 15)


    @unittest.skipIf(WINDOWS, "giving a program fewer processor cores needs Linux")
    @unittest.skipIf((os.cpu_count() or 1) < 4, "needs four processor cores")
    def test_work_is_shared_by_measured_speed(self):
        """One laptop gets three processor cores and the other one gets one."""
        self.laptop("fast", measure=True, cores={0, 1, 2})
        self.laptop("slow", measure=True, cores={3})
        both = self.wait(lambda: (a := self.seen("fast")) and (b := self.seen("slow")) and a["speed"]
                         and b["speed"] and (a["speed"], b["speed"]), "both speed tests", 90)
        self.assertGreater(both[0] / both[1], 1.8)
        job = self.finished_well(self.add(500), 24)
        self.assertGreater(job["shares"]["fast"], 1.6 * job["shares"]["slow"])
        print(f"\nmeasured speed {both[0]:.1f} to {both[1]:.1f}; frames by laptop: {job['shares']}")

    def test_preview_sound_and_urgent(self):
        """A preview, then the full render with two sounds, overtaking another job."""
        self.laptop("steady")
        first = self.add(150, "&end=24")
        self.wait(lambda: self.rendering("steady"), "the first job")
        jid = self.add(80 if WINDOWS else 300, "&preview=1", special="sound")
        with open(self.folder / "manager" / "voice.wav", "wb") as f:
            import wave
            with wave.open(f, "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
                w.writeframes(bytes(range(256)) * 32 * 5)       # 2.56 seconds
        voice = (self.folder / "manager/voice.wav").read_bytes()
        self.post(f"/api/jobs/{jid}/sound?name=my%20voice.wav", voice)
        job = self.wait(lambda: (j := self.job(jid))["state"] == "previewed" and j, "the preview")
        self.assertLess(self.job(first)["done"], 24)            # the preview went first
        self.assertEqual((len(job["previews"]), job["video"]), (8, False))
        self.assertTrue(job["full"])
        status, picture = self.ask("GET", f"/api/jobs/{jid}/frame/1")
        self.assertEqual((status, int.from_bytes(picture[16:20], "big")), (200, 320))
        self.post(f"/api/jobs/{jid}/urgent", {"urgent": True})
        self.post(f"/api/jobs/{jid}/approve")
        job = self.finished_well(jid, 24)
        self.assertLess(self.job(first)["done"], 24)            # so did the urgent job
        self.assertTrue(job["info"]["has_sound"])
        self.assertIn("2 seconds longer", job["sound_note"])
        if shutil.which("ffprobe"):
            def codecs():
                return subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                                       str(self.folder / f"manager/jobs/{jid}/video.mp4")],
                                      capture_output=True, text=True).stdout.split()
            self.assertEqual(codecs(), ["h264", "aac"])

    def test_hot_laptop_pauses_and_carries_on(self):
        self.laptop("warm")
        jid = self.add(1200 if WINDOWS else 2500, "&start=1&end=3")
        self.wait(lambda: self.rendering("warm"), "warm to render")
        self.owner("warm", idle=9999, card_heat=95)
        self.wait(lambda: self.seen("warm")["cooling"], "the pause", 40)
        done = self.job(jid)["done"]
        time.sleep(4)
        self.assertEqual(self.job(jid)["done"], done)
        self.owner("warm", idle=9999, card_heat=60)
        job = self.finished_well(jid, 3)
        self.assertEqual(job["problem"], "")
        self.assertNotIn("handed back", (self.folder / "warm.log").read_text())

    def test_black_frames_are_checked(self):
        """The scene fades in from black, so its first frames are black on purpose."""
        self.laptop("a")
        self.laptop("b")
        job = self.finished_well(self.add(20, special="fade"), 24, different=False)
        self.assertIn(1, job["black"])
        self.assertEqual(job["fixed"], {})

    def test_button_inside_blender(self):
        """Installs the add-on in Blender, as a person would, and presses its button."""
        status, raw = self.ask("GET", "/api/blender-addon.zip")
        self.assertEqual(status, 200)
        addon = self.folder / "addon.zip"
        addon.write_bytes(raw)
        blend = self.scene(20, "texture")
        user = self.folder / "blender-user"
        done = subprocess.run([BLENDERS[newest(BLENDERS)], "--background", str(blend), "--python",
                               str(ROOT / "tests/press_button.py"), "--", str(addon)], capture_output=True, text=True,
                              errors="replace", timeout=120, env={
                                  **os.environ, "BLENDER_USER_RESOURCES": str(user), "BLENDER_USER_SCRIPTS": str(user / "scripts"),
                                  "BLENDER_USER_CONFIG": str(user / "config")})
        self.assertIn("SENT Sent. Follow it", done.stdout, done.stdout[-1500:] + done.stderr[-1500:])
        job = self.wait(lambda: (j := self.state()["jobs"][0])["state"] != "checking" and j, "the check")
        # Held would mean that the texture did not travel along.
        self.assertEqual((job["state"], job["name"], job["urgent"], job["stage"], job["warnings"]),
                         ("queued", "texture", True, "preview", []))

    def test_other_internet_connection(self):
        """The laptop is reached over a slow line that breaks all the time. The line is dead
        for a while, and in that time the laptop is even switched off once."""
        self.manager.kill()
        self.manager.wait()
        control = self.folder / "line.json"

        def line(up=True):
            write_json(control, {"up": up, "speed": 3e6, "cut": 7e6})

        line()
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
        # Stands in for Tailscale's address, and hides the direct way that only this test has.
        self.start_manager(FARM_PRIVATE_ADDRESS="127.0.0.1", FARM_ADDRESSES=f"127.0.0.1:{port}")
        self.running.append(subprocess.Popen(
            [sys.executable, str(ROOT / "tests/bad_line.py"), str(port), str(self.port), str(control)]))
        laptop = self.laptop("away", port=port)
        self.wait(lambda: self.seen("away"), "the laptop")
        self.assertTrue(self.seen("away")["far"])
        jid = self.add(120 if WINDOWS else 400, special="heavy")
        self.assertGreater((self.folder / "heavy.blend").stat().st_size, 15e6)
        self.wait(lambda: self.job(jid)["done"] >= 2, "two frames", 120)

        line(up=False)
        time.sleep(1)
        done = self.job(jid)["done"]
        box = self.folder / "away/outbox"
        self.wait(lambda: len(list(box.glob("*.json"))) >= 4, "work without a connection")
        self.assertEqual(self.job(jid)["done"], done)
        laptop.kill()
        laptop.wait()
        kept = {x.stem.split("-")[2] for x in box.glob("*.json")}
        self.laptop("away", port=port)
        time.sleep(2)
        line()
        self.finished_well(jid, 24)
        log = (self.folder / "away.log").read_text()
        self.assertIn("finished frames from last time", log)
        began = log[log.index("from last time"):]
        for frame in kept:      # none of them was rendered twice
            self.assertNotRegex(began, rf"frame {frame}\b")
        self.assertEqual(self.job(jid)["shares"], {"away": 24})
        self.assertEqual(list(box.iterdir()), [])
        print(f"\n{len(kept)} frames were rendered without a connection and kept")

    def test_laptop_updates_itself(self):
        """The manager gets new code. The laptop takes it between two frames."""
        self.manager.kill()
        self.manager.wait()
        code = self.folder / "manager-code"
        shutil.copytree(ROOT, code, ignore=shutil.ignore_patterns(".git", "__pycache__", "tests"))
        self.start_manager(code)
        _, raw = self.ask("GET", "/api/laptop-app.zip")
        (self.folder / "app.zip").write_bytes(raw)
        with zipfile.ZipFile(self.folder / "app.zip") as z:
            z.extractall(self.folder / "unpacked")
        app = self.folder / "unpacked/laptop-render-farm"
        self.laptop("self", root=app)
        jid = self.add(100 if WINDOWS else 300, "&start=1&end=12")
        self.wait(lambda: self.job(jid)["done"] >= 1, "a frame")

        self.manager.kill()
        self.manager.wait()
        worker = code / "farm/worker.py"
        worker.write_text(worker.read_text("utf-8").replace('log("Ready. Leave', 'log("NEW CODE. Leave'), "utf-8")
        self.start_manager(code)
        self.wait(lambda: "NEW CODE" in (self.folder / "self.log").read_text(), "the update", 60)
        self.assertEqual((app / "farm/worker.py").read_bytes(), worker.read_bytes())
        self.finished_well(jid, 12)
        log = (self.folder / "self.log").read_text()
        self.assertEqual(log.count("was updated"), 1)
        self.assertNotIn("handed back", log)        # never in the middle of a frame
        self.assertFalse(read_json(app / "update/state.json")["trial"])


if __name__ == "__main__":
    unittest.main()
