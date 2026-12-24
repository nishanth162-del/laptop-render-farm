"""The laptop app. Waits until nobody is using the laptop, renders frames for the
manager, and gives the laptop back the moment its owner returns."""
import argparse
import os
import platform
import shutil
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

from . import idle
from .client import Client, Refused, Unreachable
from .common import (DEFAULT_PORT, MAC, PROTOCOL, ROOT, WINDOWS, clean_code, find_blenders, log,
                     newest, read_json, remove_tree, blender_command, quiet_process,
                     unpack_project, write_json)
from .renderer import Renderer, RenderFailed, Stopped

KEEP_PROJECTS = 3       # finished projects kept on disk, in case a job is retried


def home_folder():
    if WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    elif MAC:
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    return base / "LaptopRenderFarm"


class Worker:
    def __init__(self, home, client, name, laptop_id, blenders, card):
        self.home = home
        self.client = client
        self.id = laptop_id
        self.blenders = blenders
        self.info = {"id": laptop_id, "name": name, "system": f"{platform.system()} {platform.release()}",
                     "blenders": sorted(blenders), "card": card, "protocol": PROTOCOL}
        # Used until the manager sends the settings chosen on the web page.
        self.settings = {"mode": "idle", "idle_minutes": 5, "battery": False, "cpu_only": False}
        self.work_waiting = False
        self.usable = False
        self.why = "Starting"
        self.task = None        # (job, frame) in hand
        self.phase = ""
        self.not_needed = None  # (job, frame) the manager told us to drop
        self.online = None
        self.renderer = None
        self.renderer_for = None
        self.last_frame = 0
        self.quit = threading.Event()

    # ------------------------------------------------- may we use the laptop?

    def look(self, load):
        """Returns (usable, reason). Starting needs a quiet laptop; carrying on only
        needs that nobody has touched it."""
        mode = self.settings["mode"]
        if mode == "paused":
            return False, "Paused"
        if not self.settings["battery"] and idle.on_battery():
            return False, "On battery"
        if mode == "always":
            return True, "Free"
        away = idle.idle_seconds()
        if away is None:
            return False, "Cannot tell if this laptop is in use. Choose Always on the web page."
        working = self.usable and (self.task is not None or self.renderer is not None)
        if away < (5 if working else self.settings["idle_minutes"] * 60):
            load.reset()
            return False, "In use"
        if idle.full_screen():
            return False, "In use (full screen)"
        if working:
            load.reset()        # the load is our own
            return True, "Free"
        load.sample()
        busy = load.busy()
        if busy is None:
            return self.usable, "Free" if self.usable else "Checking if it is busy"
        return (False, "Busy with other programs") if busy else (True, "Free")

    def watch(self):
        """Runs on the main thread, about once a second."""
        load = idle.Load()
        awake = False
        while not self.quit.wait(1):
            try:
                usable, why = self.look(load)
            except Exception as problem:    # never keep a laptop because a check broke
                usable, why = False, f"Idle check failed: {problem}"
            if why != self.why:
                log(why)
            self.usable, self.why = usable, why
            # While there is work, do not fall asleep just before the idle time is reached.
            want = (self.work_waiting and self.settings["mode"] != "paused" and why != "On battery")
            if want != awake:
                idle.keep_awake(want)
                awake = want
        if awake:
            idle.keep_awake(False)

    # ---------------------------------------------------- telling the manager

    def beat(self):
        while not self.quit.is_set():
            try:
                task = self.task
                reply = self.client.call("POST", "/api/w/beat", {
                    **self.info, "usable": self.usable, "why": self.why,
                    "task": task, "phase": self.phase if task else ""})
                self.settings = reply["settings"]
                self.work_waiting = reply["work"]
                if reply["drop"]:
                    self.not_needed = task
                self.tidy(reply["jobs"])
                if self.online is not True:
                    log(f"Connected to the manager at {self.client.address}.")
                    self.online = True
            except Refused as problem:
                if self.online is not False:
                    log(str(problem))
                self.online = False
            except Unreachable:
                if self.online is not False:
                    log("Cannot reach the manager. Still trying.")
                self.online = False
                self.client.find()
            except Exception as problem:
                log(f"Unexpected problem: {problem!r}")
            self.quit.wait(3)

    def tidy(self, jobs):
        """Delete copies of projects that the manager no longer needs."""
        folders = [p for p in (self.home / "projects").glob("*")
                   if p.is_dir() and p.name.split("-")[0] not in jobs
                   and not (self.task and p.name.startswith(f"{self.task[0]}-"))
                   and not (self.renderer_for and p.name == self.renderer_for[0])]
        folders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in folders[KEEP_PROJECTS:]:
            remove_tree(old)

    # ----------------------------------------------------------- doing frames

    def should_stop(self):
        return not self.usable or self.quit.is_set() or (
            self.task is not None and self.not_needed == self.task)

    def project(self, job):
        """Path of the project on this laptop, copied from the manager the first time."""
        folder = self.home / "projects" / f"{job['id']}-{job['sha'][:12]}"
        if not (folder / "ready").exists():
            self.phase = "Copying the project"
            remove_tree(folder)
            folder.mkdir(parents=True)
            package = folder / "package"
            if shutil.disk_usage(folder).free < job["size"] * 3 + (1 << 30):
                raise RenderFailed("Not enough free disk space for this project.")
            if not self.client.download(f"/api/w/project/{job['id']}", package,
                                        lambda: not self.should_stop()):
                raise Stopped()
            unpack_project(package, job["blend"], folder / "files")
            package.unlink()
            (folder / "ready").touch()
        os.utime(folder)
        return folder.name, folder / "files" / job["blend"]

    def close_renderer(self):
        if self.renderer:
            self.renderer.close()
            self.renderer = self.renderer_for = None

    def do(self, job, frame):
        options = {**job["options"], "gpu": not self.settings["cpu_only"]}
        folder, blend = self.project(job)
        wanted = (folder, job["blender"], str(sorted(options.items())))
        if self.renderer_for != wanted:
            self.close_renderer()
            self.phase = "Opening the project"
            self.renderer = Renderer(self.blenders[job["blender"]], blend, options,
                                     self.home, self.should_stop)
            self.renderer_for = wanted
        self.phase = "Rendering"
        return self.renderer.render(frame)

    def deliver(self, job, frame, picture, seconds):
        """A finished frame is worth keeping, so keep trying if the network drops."""
        self.phase = "Sending the frame"
        for wait in [2, 5, 10, 20] + [30] * 20:
            try:
                self.client.call("POST", f"/api/w/frame/{job['id']}/{frame}/{self.id}/{seconds:.2f}",
                                 file=picture, timeout=120)
                return
            except Unreachable:
                if self.quit.wait(wait):
                    return
        log(f"Gave up sending frame {frame}.")

    def give_back(self, job, frame, error=None):
        try:
            self.client.call("POST", "/api/w/return",
                             {"id": self.id, "job": job["id"], "frame": frame, "error": error})
        except (Refused, Unreachable):
            pass    # the manager notices by itself within half a minute

    def work(self):
        while not self.quit.is_set():
            if not self.usable or not self.work_waiting or not self.online:
                self.close_renderer()
                self.quit.wait(0.5)
                continue
            try:
                order = self.client.call("POST", "/api/w/take", {"id": self.id})
            except (Refused, Unreachable):
                self.quit.wait(3)
                continue
            if not order:
                if self.renderer and time.monotonic() - self.last_frame > 20:
                    self.close_renderer()
                self.quit.wait(2)
                continue
            job, frame = order["job"], order["frame"]
            self.phase, self.not_needed = "Getting ready", None
            self.task = [job["id"], frame]
            log(f"{job['name']}: frame {frame}")
            try:
                picture, seconds = self.do(job, frame)
                self.deliver(job, frame, picture, seconds)
            except Stopped:
                self.close_renderer()
                log(f"Frame {frame} handed back: "
                    + ("no longer needed" if self.usable and not self.quit.is_set() else self.why.lower()))
                self.give_back(job, frame)
            except Unreachable:
                self.quit.wait(3)
            except Exception as problem:
                self.close_renderer()
                text = str(problem) or repr(problem)
                log(f"Frame {frame} failed: {text}")
                self.give_back(job, frame, text[-1500:])
            finally:
                self.task = None
                self.last_frame = time.monotonic()
        self.close_renderer()

    def run(self):
        threads = [threading.Thread(target=self.beat, daemon=True),
                   threading.Thread(target=self.work, daemon=True)]
        for t in threads:
            t.start()
        try:
            self.watch()
        except KeyboardInterrupt:
            log("Closing.")
        self.quit.set()
        threads[1].join(15)
        try:
            self.client.call("POST", "/api/w/bye", {"id": self.id}, timeout=3)
        except (Refused, Unreachable):
            pass


# ------------------------------------------------------------------- startup

def pairing(home, args):
    """Where the manager is, and the join code. From the download, or typed once."""
    if args.manager and args.key:
        return {"manager": args.manager, "key": clean_code(args.key), "farm": None}
    packed = read_json(ROOT / "join.json")
    saved = read_json(home / "join.json")
    if packed and (not saved or packed["key"] != saved["key"]):
        return packed
    if saved:
        return saved
    print("\nThis laptop has not joined a render farm yet.")
    print("On the manager's web page, open 'Add a laptop' to see these two things.\n")
    address = input(f"Manager address (like 192.168.1.20:{DEFAULT_PORT}): ").strip()
    address = address.removeprefix("http://").strip("/")
    return {"manager": address, "key": clean_code(input("Join code: ")), "farm": None}


def join(home, client):
    """Wait until the manager answers, then remember it."""
    told = False
    while True:
        try:
            hello = client.call("GET", "/api/w/hello")
            break
        except Unreachable:
            if not told:
                log(f"Looking for the manager at {client.address}. Is it switched on and on the same Wi-Fi?")
                told = True
            client.find()
            time.sleep(3)
    if hello["protocol"] != PROTOCOL:
        sys.exit("This laptop app is from a different version than the manager. "
                 "Get it again from 'Add a laptop' on the web page.")
    client.farm_id = hello["farm"]
    write_json(home / "join.json",
               {"manager": client.address, "key": client.key, "farm": hello["farm"]})


def graphics_card(blenders, home):
    """What Cycles can render with here, for the web page."""
    import subprocess
    out = home / "card.json"
    out.unlink(missing_ok=True)
    try:
        subprocess.run(blender_command(blenders[newest(blenders)], "devices.py", out),
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=180, **quiet_process())
    except (OSError, subprocess.SubprocessError):
        pass
    return read_json(out, {"kind": "CPU", "names": []})


def one_at_a_time(home):
    """Two copies on one laptop would fight over it."""
    lock = open(home / "running.lock", "a+")
    try:
        if WINDOWS:
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("The laptop app is already running here.")
    return lock


def main():
    parser = argparse.ArgumentParser(description="Render frames while this laptop is not in use.")
    parser.add_argument("--manager", help="manager address, like 192.168.1.20:8470")
    parser.add_argument("--key", help="join code from the web page")
    parser.add_argument("--name", default=socket.gethostname(), help="name shown on the web page")
    parser.add_argument("--home", type=Path, default=home_folder(), help=argparse.SUPPRESS)
    args = parser.parse_args()
    home = args.home.resolve()
    home.mkdir(parents=True, exist_ok=True)
    lock = one_at_a_time(home)      # noqa: F841 - held until the program ends

    log("Looking for Blender...")
    blenders = find_blenders()
    if not blenders:
        sys.exit("Blender is not installed on this laptop. Install it from blender.org, then start this again.")
    pair = pairing(home, args)
    client = Client(pair["manager"], pair["key"], pair.get("farm"))
    try:
        join(home, client)
    except Refused as problem:
        sys.exit(str(problem))
    me = read_json(home / "laptop.json") or {"id": uuid.uuid4().hex}
    write_json(home / "laptop.json", me)
    card = graphics_card(blenders, home)
    log(f"Blender {', '.join(sorted(blenders))}. "
        + (f"Graphics card: {', '.join(card['names'])}." if card["names"] else "Rendering on the processor."))
    log("Ready. Leave this window open. Close it to stop helping.")
    Worker(home, client, args.name, me["id"], blenders, card).run()
