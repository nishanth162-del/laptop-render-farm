"""The laptop app. Waits until nobody is using the laptop, renders frames for the
manager, and gives the laptop back the moment its owner returns."""
import argparse
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import hardware, idle, unreal, update
from .client import CalledOff, Client, Refused, Unreachable
from .common import (DEFAULT_PORT, MAC, PROTOCOL, ROOT, WINDOWS, clean_code, find_blenders, log,
                     newest, read_json, remove_tree, blender_command, quiet_process,
                     unpack_project, write_json)
from .outbox import Outbox
from .renderer import Renderer, RenderFailed, Stopped, tie_to_us

KEEP_PROJECTS = 3       # finished projects kept on disk, in case a job is retried
RESTART = 42


def home_folder():
    if WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    elif MAC:
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    return base / "LaptopRenderFarm"


class Worker:
    def __init__(self, home, client, name, laptop_id, blenders, card, unreals=None, maker=None):
        self.home = home
        self.client = client
        self.id = laptop_id
        self.blenders = blenders
        self.unreals = unreals or {}
        self.maker = maker      # public key of the manager, for updates
        self.info = {"id": laptop_id, "name": name, "system": f"{platform.system()} {platform.release()}",
                     "blenders": sorted(blenders), "unreal": sorted(self.unreals), "card": card,
                     "memory": hardware.memory(), "card_memory": hardware.card_memory(card)}
        # Used until the manager sends the settings chosen on the web page.
        self.settings = {"mode": "idle", "idle_minutes": 5, "battery": False, "cpu_only": False,
                         "hot": 87}
        self.work_waiting = False
        self.usable = False
        self.why = "Starting"
        self.task = None        # {"job", "round", "frames"} in hand
        self.phase = ""
        self.not_needed = None  # the task the manager told us to drop
        self.heat = {}
        self.cooling = False
        self.note = ""
        self.new_version = False
        self.outbox = Outbox(home / "outbox", client, laptop_id)
        self.skip = set()       # frames in hand that the manager gave to somebody else
        self.version = (read_json(update.STATE) or {}).get("number", 0)
        self.exit_code = 0
        self.speeds = read_json(home / "speed.json") or {}
        self.online = None
        self.renderer = None
        self.renderer_for = None
        self.last_frame = 0
        self.hot_since = None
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

    def mind_the_heat(self):
        """Hold the render still while the laptop is too hot. It goes on where it was."""
        self.heat = hardware.temperatures()
        limit = self.settings["hot"]
        # Laptop processors are built to run hotter than graphics cards.
        over = max([t - top for t, top in ((self.heat["card"], limit), (self.heat["processor"], limit + 10))
                    if t is not None], default=None)
        renderer = self.renderer
        if self.cooling:
            if over is None or over <= -12:
                self.hot_since = None
                self.cooling = False
                if renderer:
                    renderer.freeze(False)
                    log("Cooled down. Carrying on.")
        elif renderer and over is not None and over >= 0:
            self.hot_since = self.hot_since or time.monotonic()
            if time.monotonic() - self.hot_since > 12:       # a short peak is normal
                self.cooling = True
                renderer.freeze(True)
                log(f"Too hot ({max(t for t in self.heat.values() if t is not None)} degrees). Pausing to cool down.")
        else:
            self.hot_since = None

    def heat_loop(self):
        rounds = 0
        while not self.quit.is_set():
            if rounds % 5 == 0 or self.renderer or self.cooling:
                try:
                    self.mind_the_heat()
                except Exception as problem:
                    log(f"Could not read the temperature: {problem}")
                    self.heat, self.cooling = {}, False
            rounds += 1
            self.quit.wait(4)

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
            want = ((self.work_waiting or self.task or self.outbox.items)
                    and self.settings["mode"] != "paused" and why != "On battery")
            want = bool(want)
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
                    **self.info, "usable": self.usable, "why": self.why, "speed": self.speeds.get(self.device()),
                    "heat": self.heat, "cooling": self.cooling, "note": self.note, "task": task,
                    "sending": self.outbox.waiting(),
                    "phase": "Cooling down" if self.cooling else self.phase if task else ""})
                self.settings = reply["settings"]
                self.work_waiting = reply["work"]
                if reply["drop"]:
                    self.not_needed = task and task["frames"][0]
                self.skip.update(reply.get("skip", []))
                if reply.get("addresses"):
                    self.learn(reply["addresses"])
                self.tidy(reply["jobs"])
                update.works()
                self.new_version = (reply["version"] > self.version and update.possible()
                                    and reply["version"] not in update.refused())
                if self.online is not True:
                    log(f"Connected to the manager at {self.client.address}.")
                    self.online = True
            except Refused as problem:
                if self.online is not False:
                    log(str(problem))
                self.online = False
            except Unreachable:
                if self.online is not False:
                    log("Cannot reach the manager. Still trying. Finished frames are kept.")
                self.online = False
                self.client.reach()
            except Exception as problem:
                log(f"Unexpected problem: {problem!r}")
            self.quit.wait(3)

    def learn(self, addresses):
        """Remember every way to the manager, for the next start too."""
        before = list(self.client.addresses)
        self.client.learn(addresses)
        if self.client.addresses != before:
            saved = read_json(self.home / "join.json") or {}
            write_json(self.home / "join.json", {**saved, "others": self.client.addresses})

    def tidy(self, jobs):
        """Delete copies of projects that the manager no longer needs."""
        folders = [p for p in (self.home / "projects").glob("*")
                   if p.is_dir() and p.name.split("-")[0] not in jobs
                   and not (self.task and p.name.startswith(f"{self.task['job']}-"))
                   and not (self.renderer_for and p.name == self.renderer_for[0])]
        folders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in folders[KEEP_PROJECTS:]:
            remove_tree(old)

    # ----------------------------------------------------------- doing frames

    def should_stop(self):
        return not self.usable or self.quit.is_set() or (
            self.task is not None and self.not_needed == self.task["frames"][0])

    def project(self, job):
        """Path of the project on this laptop, copied from the manager the first time."""
        folder = self.home / "projects" / f"{job['id']}-{job['sha'][:12]}"
        if not (folder / "ready").exists():
            self.phase = "Copying the project"
            folder.mkdir(parents=True, exist_ok=True)
            package = folder / "package"        # what arrived before a restart is still there
            if shutil.disk_usage(folder).free < job["size"] * 3 + (1 << 30):
                raise RenderFailed("Not enough free disk space for this project.")
            def progress(part):
                self.phase = f"Copying the project, {part:.0%}"

            try:
                if not package.exists():
                    self.client.download(f"/api/w/project/{job['id']}", package, job["size"], job["sha"],
                                         lambda: not self.should_stop(), progress)
            except CalledOff:
                raise Stopped() from None
            unpack_project(package, job["blend"], folder / "files")
            package.unlink()
            (folder / "ready").touch()
        os.utime(folder)        # the least recently used ones are deleted first
        return folder.name, folder / "files" / job["blend"]

    def close_renderer(self):
        if self.renderer:
            self.renderer.close()
            self.renderer = self.renderer_for = None

    def do(self, job, frames):
        """Render, and yield (frame, picture, report) one by one."""
        options = {**job["options"], "gpu": not self.settings["cpu_only"]}
        folder, project = self.project(job)
        if job["kind"] == "unreal":
            self.close_renderer()
            self.phase = "Rendering"
            self.renderer = unreal.UnrealRenderer(self.unreals[job["unreal"]], project, options,
                                                  self.home, self.should_stop)
            self.renderer_for = (folder, "unreal", "")
            yield from self.renderer.render(frames)
            self.close_renderer()
            return
        wanted = (folder, job["blender"], str(sorted(options.items())))
        if self.renderer_for != wanted:
            self.close_renderer()
            self.phase = "Opening the project"
            self.renderer = Renderer(self.blenders[job["blender"]], project, options,
                                     self.home, self.should_stop)
            self.renderer_for = wanted
        for frame in frames:
            if frame not in self.skip:
                self.phase = "Rendering"
                yield frame, *self.renderer.render(frame)

    def give_back(self, job, frames, error=None):
        try:
            self.client.call("POST", "/api/w/return",
                             {"id": self.id, "job": job["id"], "frames": frames, "error": error})
        except (Refused, Unreachable):
            pass    # the manager notices by itself within half a minute

    def device(self):
        """The speed is measured again when the card or the Blender changes."""
        kind = "CPU" if self.settings["cpu_only"] else self.info["card"]["kind"]
        return f"{kind} {newest(self.blenders)}"

    def measure(self):
        """Time a small standard scene, once, while nobody uses the laptop."""
        device, out = self.device(), self.home / "speed-result.json"
        out.unlink(missing_ok=True)
        self.note = "Measuring its speed"
        log("Measuring how fast this laptop renders. This happens once.")
        process = subprocess.Popen(
            blender_command(self.blenders[newest(self.blenders)], "speed_test.py", out,
                            int(not self.settings["cpu_only"])),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **quiet_process())
        release = tie_to_us(process) if WINDOWS else None
        try:
            until = time.monotonic() + 300
            while process.poll() is None:
                if not self.usable or self.quit.is_set():
                    return      # the owner is back: try again another time
                if time.monotonic() > until:
                    break
                self.quit.wait(0.3)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if release:
                release()
            self.note = ""
        speed = (read_json(out) or {}).get("speed")
        self.speeds[device] = speed or 0        # 0: could not be measured, do not repeat
        write_json(self.home / "speed.json", self.speeds)
        log(f"Speed: {speed}" if speed else "The speed could not be measured.")

    def update(self):
        """Between frames only: take the manager's newer laptop app and start again."""
        self.new_version = False
        try:
            package = self.client.call("GET", "/api/w/update", timeout=60)
            update.install(package, self.client.farm_id, self.maker)
        except Unreachable:
            return
        except (Refused, ValueError, SyntaxError, OSError, KeyError) as problem:
            log(f"The manager's new laptop app was not installed: {problem}")
            self.version = float("inf")         # do not ask again until the next start
            return
        self.exit_code = RESTART
        self.quit.set()

    def work(self):
        while not self.quit.is_set():
            if self.new_version and self.maker:
                self.close_renderer()
                self.update()
                continue
            if not self.usable or not self.online:
                self.close_renderer()
                self.quit.wait(0.5)
                continue
            if self.device() not in self.speeds:
                self.close_renderer()
                self.measure()
                continue
            if not self.work_waiting or self.cooling or self.outbox.full():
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
            job, left = order["job"], list(order["frames"])
            self.phase, self.not_needed, self.skip = "Getting ready", None, set()
            self.task = {"job": job["id"], "round": order["round"], "frames": left}
            log(f"{job['name']}: frame {left[0]}" + (f" to {left[-1]}" if len(left) > 1 else ""))
            try:
                for frame, picture, report in self.do(job, list(left)):
                    self.outbox.put(job["id"], order["round"], frame, picture, report)
                    left = [n for n in left[left.index(frame) + 1:] if n not in self.skip]
                    if left:
                        self.task = {**self.task, "frames": left}
                        self.phase = "Rendering"
            except Stopped:
                self.close_renderer()
                log(f"Frame {left[0]} handed back: "
                    + ("no longer needed" if self.usable and not self.quit.is_set() else self.why.lower()))
                self.give_back(job, left)
            except Unreachable:
                self.quit.wait(3)
            except Exception as problem:
                self.close_renderer()
                text = str(problem) or repr(problem)
                log(f"Frame {left[0]} failed: {text}")
                self.give_back(job, left, text[-1500:])
            finally:
                self.task = None
                self.last_frame = time.monotonic()
        self.close_renderer()

    def run(self):
        sender = threading.Thread(target=self.outbox.loop, args=(self.quit, lambda: self.online), daemon=True)
        threads = [threading.Thread(target=self.beat, daemon=True),
                   threading.Thread(target=self.work, daemon=True),
                   threading.Thread(target=self.heat_loop, daemon=True)]
        for t in [*threads, sender]:
            t.start()
        try:
            self.watch()
        except KeyboardInterrupt:
            log("Closing.")
        self.quit.set()
        threads[1].join(15)
        sender.join(10)
        if self.outbox.items:
            log(f"{len(self.outbox.items)} finished frames are kept here and are sent at the next start.")
        try:
            self.client.call("POST", "/api/w/bye", {"id": self.id}, timeout=3)
        except (Refused, Unreachable):
            pass
        return self.exit_code


# ------------------------------------------------------------------- startup

def pairing(home, args):
    """Where the manager is, and the join code. From the download, or typed once."""
    if args.manager and args.key:
        return {**(read_json(home / "join.json") or {"farm": None}),
                "manager": args.manager, "key": clean_code(args.key)}
    packed = read_json(ROOT / "join.json")
    saved = read_json(home / "join.json")
    if packed and (not saved or packed["key"] != saved["key"]):
        return packed
    if packed and saved:        # a newer download may know another way to the manager
        saved["others"] = list(dict.fromkeys([*saved.get("others", []), packed["manager"], *packed.get("others", [])]))
    if saved:
        return saved
    print("\nThis laptop has not joined a render farm yet.")
    print("On the manager's web page, open 'Add a laptop' to see these two things.\n")
    address = input(f"Manager address (like 192.168.1.20:{DEFAULT_PORT}): ").strip()
    address = address.removeprefix("http://").strip("/")
    return {"manager": address, "key": clean_code(input("Join code: ")), "farm": None}


def join(home, client, pair):
    """Wait until the manager answers, then remember it."""
    told = False
    while True:
        try:
            hello = client.call("GET", "/api/w/hello", timeout=6)
            break
        except Unreachable:
            if not told:
                log(f"Looking for the manager at {', '.join(client.addresses)}. Is it switched on? Laptops on "
                    "different internet connections both need Tailscale or NetBird to be connected.")
                told = True
            if not client.reach():
                time.sleep(3)
    client.farm_id = hello["farm"]
    # Whoever this laptop first joined is the only one it will ever take updates from.
    maker = pair.get("maker") or hello["maker"]
    client.learn(hello.get("addresses", []))
    write_json(home / "join.json", {"manager": client.address, "key": client.key,
                                    "farm": hello["farm"], "maker": maker, "others": client.addresses})
    if hello["protocol"] != PROTOCOL:
        number = (read_json(update.STATE) or {}).get("number", 0)
        if update.possible() and hello.get("version", 0) > number and hello["version"] not in update.refused():
            try:
                update.install(client.call("GET", "/api/w/update", timeout=60), hello["farm"], maker)
                return None
            except (Refused, Unreachable, ValueError, SyntaxError, OSError) as problem:
                log(f"The manager's laptop app was not installed: {problem}")
        sys.exit("This laptop app is from a different version than the manager. "
                 "Get it again from 'Add a laptop' on the web page.")
    return maker


def graphics_card(blenders, home):
    """What Cycles can render with here, for the web page."""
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
    lock = one_at_a_time(home)      # held until the program ends

    log("Looking for Blender...")
    blenders = find_blenders()
    if not blenders:
        sys.exit("Blender is not installed on this laptop. Install it from blender.org, then start this again.")
    pair = pairing(home, args)
    client = Client(pair["manager"], pair["key"], pair.get("farm"), pair.get("others", ()))
    try:
        maker = join(home, client, pair)
    except Refused as problem:
        sys.exit(str(problem))
    if maker is None:
        lock.close()
        return RESTART
    me = read_json(home / "laptop.json") or {"id": uuid.uuid4().hex}
    write_json(home / "laptop.json", me)
    card = graphics_card(blenders, home)
    log(f"Blender {', '.join(sorted(blenders))}. "
        + (f"Graphics card: {', '.join(card['names'])}." if card["names"] else "Rendering on the processor."))
    log("Ready. Leave this window open. Close it to stop helping.")
    code = Worker(home, client, args.name, me["id"], blenders, card, unreal.find(), maker).run()
    lock.close()
    return code
