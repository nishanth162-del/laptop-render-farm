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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from farm.common import WINDOWS, find_blenders, newest, read_json, sha256_file  # noqa: E402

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
            process.kill()
            process.wait()
        if os.environ.get("KEEP"):
            print("kept", self.folder)
        else:
            time.sleep(1)
            shutil.rmtree(self.folder, ignore_errors=True)

    def launch(self, *command, name, **env):
        out = open(self.folder / f"{name}.log", "ab")
        process = subprocess.Popen([sys.executable, str(ROOT / "run.py"), *map(str, command)], stdout=out,
                                   stderr=out, stdin=subprocess.DEVNULL, env={**os.environ, **env})
        out.close()
        self.running.append(process)
        return process

    def start_manager(self):
        self.manager = self.launch("manager", "--port", self.port, "--no-browser",
                                   "--folder", self.folder / "manager", name="manager")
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

    def laptop(self, name, idle=9999):
        self.owner(name, idle=idle)
        return self.launch("laptop", "--manager", f"127.0.0.1:{self.port}", "--key", self.config["key"],
                           "--name", name, "--home", self.folder / name, name=name,
                           FARM_FAKE_IDLE=str(self.folder / f"{name}.json"))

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
        return me and me["task"] and me["task"]["phase"] == "Rendering" and me["task"]["frame"]

    def add(self, samples, query=""):
        self.script = self.folder / "script-ran"
        blend = self.folder / "film.blend"
        subprocess.run([BLENDERS[newest(BLENDERS)], "--background", "--python", str(ROOT / "tests/make_scene.py"),
                        "--", str(blend), str(samples), str(self.script)], check=True, capture_output=True)
        self.script.unlink(missing_ok=True)
        status, raw = self.ask("POST", f"/api/jobs?name=film.blend{query}", blend.read_bytes())
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["id"]

    def job(self, jid):
        return next(j for j in self.state()["jobs"] if j["id"] == jid)

    def finished_well(self, jid, total):
        job = self.wait(lambda: (j := self.job(jid))["state"] in ("done", "failed", "broken") and j, "the job", 150)
        self.assertEqual((job["state"], job["done"], job["error"]), ("done", total, ""))
        status, video = self.ask("GET", f"/api/jobs/{jid}/video")
        self.assertEqual((status, video[4:8]), (200, b"ftyp"))
        frames = list((self.folder / f"manager/jobs/{jid}/frames").glob("*.png"))
        self.assertEqual(len(frames), total)
        self.assertEqual(len({sha256_file(f) for f in frames}), total, "every frame shows something else")
        if shutil.which("ffprobe"):
            count = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                                    "stream=nb_read_frames", "-of", "csv=p=0",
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


if __name__ == "__main__":
    unittest.main()
