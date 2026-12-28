"""The manager: the web page, the laptops' meeting point, and the video joiner."""
import argparse
import io
import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import addon, ed25519, idle, looks, network, unreal, update
from .alerts import Alerts
from .common import (DEFAULT_PORT, PROTOCOL, ROOT, WINDOWS, blender_command, clean_code, find_blenders, is_zip,
                     lan_ip, log, make_code, newest, quiet_process, read_json, replace, sha256,
                     sha256_file, sign, signature_ok, unpack_project, write_json)
from .jobs import Farm

MAX_PIECE = 16 << 20
MAX_FRAME = 512 << 20           # a single picture larger than this is a mistake
SOUNDS = (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac")
WORKER_FILES = ["run.py", "Start-Laptop.bat", "Start-With-Windows.bat", "find_python.bat",
                "start-laptop.sh", *update.FILES]


class Problem(Exception):
    """Something to tell the person or laptop that asked."""

    def __init__(self, text, status=400):
        super().__init__(text)
        self.status = status


class Manager:
    def __init__(self, folder, port, blenders):
        self.folder = folder
        (folder / "jobs").mkdir(parents=True, exist_ok=True)
        self.config = read_json(folder / "config.json") or {
            "key": clean_code(make_code(24)), "password": make_code(12), "farm": secrets.token_hex(8)}
        self.config.setdefault("maker", ed25519.new_secret().hex())     # signs new laptop apps
        app = self.config.setdefault("app", {"number": 0, "fingerprint": ""})
        if app["fingerprint"] != update.fingerprint():
            app.update(number=app["number"] + 1, fingerprint=update.fingerprint())
        self.write_config()
        self.port = port
        self.blenders = blenders
        self.alerts = Alerts(self)
        self.farm = Farm(folder, self.alerts.send)
        self.sessions = {}      # cookie -> was it opened on this computer?
        self.tickets = set()    # one-time links printed at the start
        self.nonces = {}
        self.apps = network.apps()      # private network apps, for laptops elsewhere
        self.asked_apps = time.monotonic()
        self.lane = {}          # one lock for each file that is arriving in pieces
        self.taken = {}         # projects that arrived, so that a repeated request adds none twice
        (folder / "incoming").mkdir(exist_ok=True)
        self.wrong = []         # times of wrong passwords
        self.guard = threading.Lock()
        self.chores = queue.Queue()
        for job in self.farm.jobs.values():
            if job["state"] == "checking":
                self.chores.put(("check", job))
            elif job["state"] == "joining":
                self.chores.put(("join", job))

    # ------------------------------------------------------------- the network

    def private(self):
        """This computer's addresses that work from another internet connection."""
        return [x["address"] for x in self.apps if x["address"]]

    def ask_apps(self):
        self.asked_apps = time.monotonic()
        self.apps = network.apps()

    def allowed(self, source, local):
        """The home network, and our own private network. Never the open internet."""
        source = ipaddress.ip_address(source)
        if source.is_private or source.is_loopback:
            return True
        # Phone networks use the same range as Tailscale, so it must have come in through
        # the app: only then did it arrive at the address that the app gave us.
        if source in network.SHARED:
            if local not in self.private() and time.monotonic() - self.asked_apps > 5:
                self.ask_apps()
            return local in self.private()
        return False

    def addresses(self):
        if os.environ.get("FARM_ADDRESSES"):        # for tests
            return os.environ["FARM_ADDRESSES"].split(",")
        return [f"{x}:{self.port}" for x in [lan_ip(), *self.private()]]

    def network_loop(self):
        """Tailscale may be installed or signed in to while we run."""
        while True:
            time.sleep(15 if not self.private() else 120)
            self.ask_apps()

    def write_config(self):
        write_json(self.folder / "config.json", self.config)
        if not WINDOWS:
            os.chmod(self.folder / "config.json", 0o600)

    # ----------------------------------------------------------- Blender chores

    def blender(self, job, script, *args, timeout=6 * 3600):
        logfile = self.farm.dir(job) / f"{Path(script).stem}.log"
        with open(logfile, "wb") as out:
            subprocess.run(blender_command(self.blenders[job["blender"]], script, *args),
                           stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                           timeout=timeout, **quiet_process())

    def check(self, job):
        folder = self.farm.dir(job)
        try:
            unpack_project(folder / "package", job["blend"], folder / "project")
            if job["kind"] == "unreal":
                info = {**job["info"], "fps_base": 1, "step": 1}
            else:
                report = folder / "check.json"
                self.blender(job, "check_project.py", folder / "project" / job["blend"], folder / "project",
                             report, folder / "project-sound.flac", json.dumps(job["wishes"]), timeout=3600)
                info = read_json(report) or {"error": "Blender could not open this project."}
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as problem:
            info = {"error": f"The project could not be read: {problem}"}
        finally:
            shutil.rmtree(folder / "project", ignore_errors=True)
        self.farm.checked(job, info)

    def added_sound(self, job):
        """The sound file somebody added to this job, if any."""
        return next(self.farm.dir(job).glob("sound.*"), None)

    def join(self, job):
        folder = self.farm.dir(job)
        info = job["info"]
        names = [self.farm.picture(job, n).name for n in sorted(map(int, job["frames"]))
                 if self.farm.picture(job, n).exists()]
        complete = len(names) == len(job["frames"]) and info.get("step", 1) == 1
        project_sound = folder / "project-sound.flac"       # only fits if no frame is missing
        sounds = [str(project_sound)] if complete and project_sound.exists() else []
        if self.added_sound(job):
            sounds.append(str(self.added_sound(job)))
        out, report = folder / "joining.mp4", folder / "joined.json"
        for old in (out, report):
            old.unlink(missing_ok=True)
        plan = folder / "join.json"
        write_json(plan, {"folder": str(self.farm.pictures(job)), "names": names, "out": str(out),
                          "fps": info["fps"], "fps_base": info["fps_base"], "sounds": sounds,
                          "report": str(report)})
        try:
            self.blender(job, "join_video.py", plan)
        except (OSError, KeyError, subprocess.SubprocessError) as problem:
            log(f"Joining failed: {problem}")
        told = read_json(report) or {}
        with self.farm.lock:
            good = out.exists() and out.stat().st_size > 0
            if good:
                replace(out, self.farm.video(job))
            job["video"] = good or self.farm.video(job).exists()
            job["error"] = "" if good else "The frames are ready, but they could not be joined into a video."
            job["sound_note"] = told.get("note", "")
            if job["state"] == "joining":
                job["state"] = "failed" if any(
                    f["state"] == "failed" for f in job["frames"].values()) else "done"
            self.farm.changed = True
        log(f"{job['name']}: " + ("video ready" if good else "video could not be made"))
        self.alerts.send("finished" if good else "problem", f"job {job['id']}",
                         f"{job['name']} is finished" if good else f"{job['name']}: no video",
                         "The video is ready on the render farm page." if good else job["error"])

    def chores_loop(self):
        while True:
            kind, job = self.chores.get()
            if job["id"] not in self.farm.jobs:
                continue
            try:
                self.check(job) if kind == "check" else self.join(job)
            except Exception as problem:
                log(f"Unexpected problem with {job['name']}: {problem!r}")
                with self.farm.lock:
                    job.update(state="broken", error=str(problem))

    def clock_loop(self):
        awake = False
        while True:
            time.sleep(2)
            try:
                self.farm.tick()
                self.farm.save()
                busy = any(j["state"] in ("queued", "joining", "checking") for j in list(self.farm.jobs.values()))
                if busy != awake:
                    idle.keep_awake(busy)
                    awake = busy
            except Exception as problem:
                log(f"Unexpected problem: {problem!r}")

    def answer_lost_laptops(self):
        """Laptops that lost our address ask the whole network for it."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.bind(("", self.port))
            except OSError:
                return
            while True:
                try:
                    raw, sender = s.recvfrom(1000)
                    ask = json.loads(raw)
                    if ask["find"] == self.config["farm"]:
                        s.sendto(json.dumps({"port": self.port, "sign": sign(
                            self.config["key"], "here", ask["nonce"], self.port)}).encode(), sender)
                except (OSError, ValueError, KeyError, TypeError):
                    continue

    # ---------------------------------------------------------------- new jobs

    def project_inside(self, package, name):
        """Name of the .blend in an upload."""
        if is_zip(package):
            with zipfile.ZipFile(package) as z:
                blends = [x.replace("\\", "/") for x in z.namelist()
                          if x.lower().endswith(".blend") and not x.startswith("__MACOSX")]
            if len(blends) != 1:
                raise Problem("The zip must hold exactly one .blend file. "
                              + ("It has none." if not blends else f"It has {len(blends)}."))
            return blends[0]
        with open(package, "rb") as f:
            head = f.read(7)
        if not (head == b"BLENDER" or head[:4] == b"\x28\xb5\x2f\xfd" or head[:2] == b"\x1f\x8b"):
            raise Problem("This is not a Blender project. Choose a .blend file, or a .zip that holds one.")
        return (re.sub(r"[^\w\-. ]", "_", Path(name).stem)[:80].strip(". ") or "project") + ".blend"

    def unreal_project(self, package, wishes):
        """Reads the .uproject inside a zip, and checks what a render needs to know."""
        if not is_zip(package):
            raise Problem("An Unreal project must be a .zip of its whole folder.")
        with zipfile.ZipFile(package) as z:
            projects = [x for x in z.namelist() if x.lower().endswith(".uproject")]
            if len(projects) != 1:
                raise Problem("The zip must hold exactly one .uproject file.")
            engine = unreal.project_info(z.read(projects[0]).decode("utf-8-sig", "replace"))
        if not engine:
            raise Problem("This project uses a self-built Unreal Engine, which the farm cannot find on laptops.")
        for name in ("map", "sequence"):
            if not re.fullmatch(r"/Game/[\w/.\-]+", wishes.get(name, "")):
                raise Problem(f"Fill in the {name} as a path like /Game/Films/Shot1.")
        if "start" not in wishes or "end" not in wishes:
            raise Problem("Fill in the first and last frame of the sequence.")
        return projects[0].replace("\\", "/"), engine

    def new_job(self, name, upload, sha, blender, wishes, urgent=False, kind="blender"):
        if blender not in self.blenders:
            raise Problem(f"Blender {blender} is not installed on the manager.")
        if kind == "unreal":
            blend, engine = self.unreal_project(upload, wishes)
        else:
            blend = self.project_inside(upload, name)
        job = self.farm.add(Path(name).stem[:80] or "Project", blend, os.path.getsize(upload),
                            sha, blender, wishes, urgent, kind)
        if kind == "unreal":
            job["info"] = {"unreal": engine, "fps": wishes["fps"], "width": wishes["width"],
                           "height": wishes["height"], "engine": "UNREAL"}
        (self.farm.dir(job) / "frames").mkdir(parents=True)
        shutil.move(upload, self.farm.dir(job) / "package")
        self.chores.put(("check", job))
        return job

    def laptop_app(self):
        """The download for a new laptop, with the join code already inside."""
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name in WORKER_FILES:
                item = zipfile.ZipInfo(f"laptop-render-farm/{name}", time.localtime()[:6])
                item.compress_type = zipfile.ZIP_DEFLATED
                item.external_attr = (0o755 if name.endswith(".sh") else 0o644) << 16
                z.writestr(item, (ROOT / name).read_bytes())
            z.writestr("laptop-render-farm/join.json", json.dumps(self.invitation()))
            z.writestr("laptop-render-farm/update/state.json", json.dumps({"number": self.config["app"]["number"]}))
        return out.getvalue()

    def invitation(self):
        first, *others = self.addresses()
        return {"manager": first, "others": others, "key": self.config["key"], "farm": self.config["farm"],
                "maker": self.maker()}

    def maker(self):
        return ed25519.public(bytes.fromhex(self.config["maker"])).hex()


# --------------------------------------------------------------------- the web

class Handler(BaseHTTPRequestHandler):
    timeout = 120
    server_version = "LaptopRenderFarm"
    sys_version = ""

    @property
    def boss(self):
        return self.server.manager

    @property
    def farm(self):
        return self.server.manager.farm

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.handle_all("GET")

    def do_POST(self):
        self.handle_all("POST")

    def handle_all(self, method):
        self.nonce = None
        self.body_read = False
        try:
            if not self.boss.allowed(self.client_address[0], self.connection.getsockname()[0]):
                self.close_connection = True
                return
            url = urlsplit(self.path)
            self.query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            steps = [unquote(x) for x in url.path.strip("/").split("/")]
            if steps[:2] == ["api", "w"]:
                self.check_signature(method)
                self.laptop(method, steps[2:])
            else:
                self.page(method, steps)
        except Problem as problem:
            self.reply({"error": str(problem)}, problem.status)
        except (BrokenPipeError, ConnectionError, socket.timeout):
            self.close_connection = True
        except Exception as problem:
            log(f"Problem answering {self.path.split('?')[0]}: {problem!r}")
            try:
                self.reply({"error": "Something went wrong on the manager. See its window."}, 500)
            except OSError:
                pass

    # ---- sending and receiving

    def headers_out(self, status, kind, size, digest=None, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'")
        if self.nonce:
            self.send_header("X-Body", digest)
            self.send_header("X-Sign", sign(self.boss.config["key"], "answer", self.nonce, status, digest))
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()

    def reply(self, data, status=200, kind="application/json", extra=()):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.drain()
        self.headers_out(status, kind, len(raw), sha256(raw), extra)
        self.wfile.write(raw)

    def drain(self):
        """Read a small unread body, so the other side sees the answer and not a cut line."""
        if not self.body_read:
            self.body_read = True
            size = self.length()
            if size <= 1 << 20:
                self.rfile.read(size)

    def length(self):
        text = self.headers.get("Content-Length") or "0"
        return int(text) if text.isdigit() else 0

    def json_body(self):
        size = self.length()
        if size > 1 << 20:
            raise Problem("Too much data.", 413)
        self.body_read = True
        raw = self.rfile.read(size)
        if self.nonce and sha256(raw) != self.headers.get("X-Body"):
            raise Problem("The message was changed on the way.")
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise Problem("That was not understood.")
        return data

    def room_for(self, size):
        if shutil.disk_usage(self.boss.folder).free < size * 3 + (1 << 30):
            raise Problem("The manager's disk is nearly full.", 507)

    def file_body(self, limit=None):
        """The file that came with this request, or before it in pieces. Returns (path, sha256)."""
        import hashlib
        if "upload" in self.query:
            return self.whole(self.query["upload"], limit)
        size = self.length()
        if not size:
            raise Problem("The file is empty.")
        if limit and size > limit:
            raise Problem("The file is too large.", 413)
        self.room_for(size)
        self.body_read = True
        digest = hashlib.sha256()
        fd, path = tempfile.mkstemp(dir=self.boss.folder, prefix="upload-")
        try:
            with os.fdopen(fd, "wb") as f:
                while size:
                    block = self.rfile.read(min(size, 1 << 20))
                    if not block:
                        raise Problem("The upload was cut off.")
                    f.write(block)
                    digest.update(block)
                    size -= len(block)
            if self.nonce and digest.hexdigest() != self.headers.get("X-Body"):
                raise Problem("The file arrived damaged.")
        except BaseException:
            os.unlink(path)
            raise
        return path, digest.hexdigest()

    # ---- large files, in pieces

    def incoming(self, name):
        """Where the pieces of a file collect. Laptops name it by its fingerprint, the web
        page by a random number."""
        if not re.fullmatch(r"[0-9a-f]{64}" if self.nonce else r"[0-9a-f]{32}", name):
            raise Problem("Not found.", 404)
        return self.boss.folder / "incoming" / name

    def piece(self, name):
        """Add the next piece. The answer says how much is here, so the sender can go on from there."""
        place, size, at = self.incoming(name), self.length(), self.query.get("at", "")
        if size > MAX_PIECE or not at.isdigit():
            raise Problem("That piece is not right.", 413)
        self.room_for(size)
        self.body_read = True
        raw = self.rfile.read(size)
        if len(raw) != size or self.nonce and sha256(raw) != self.headers.get("X-Body"):
            raise Problem("The piece arrived damaged.", 409)
        with self.boss.guard:
            lane = self.boss.lane.setdefault(name, threading.Lock())
        with lane:
            have = place.stat().st_size if place.exists() else 0
            if have == int(at):
                with open(place, "ab") as f:
                    f.write(raw)
                have += size
        self.reply({"have": have})

    def whole(self, name, limit):
        place = self.incoming(name)
        if not place.exists():
            raise Problem("The upload was not found. Please send it again.", 410)
        if limit and place.stat().st_size > limit:
            place.unlink()
            raise Problem("The file is too large.", 413)
        fd, path = tempfile.mkstemp(dir=self.boss.folder, prefix="upload-")
        os.close(fd)
        replace(place, path)
        digest = sha256_file(path)
        if self.nonce and digest != name:
            os.unlink(path)
            raise Problem("The file arrived damaged. Please send it again.", 409)
        return path, digest

    def send_file(self, path, kind, digest=None, download=None):
        size = path.stat().st_size
        first, last, status, extra = 0, size - 1, 200, [("Accept-Ranges", "bytes")]
        match = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range", ""))
        if match and not self.nonce and int(match[1]) < size:       # lets videos skip ahead
            first, last, status = int(match[1]), min(int(match[2] or last), last), 206
            extra.append(("Content-Range", f"bytes {first}-{last}/{size}"))
        if download:
            extra.append(("Content-Disposition", f'attachment; filename="{download}"'))
        self.headers_out(status, kind, last - first + 1, digest, extra)
        with open(path, "rb") as f:
            f.seek(first)
            left = last - first + 1
            while left > 0:
                block = f.read(min(left, 1 << 20))
                if not block:
                    break
                self.wfile.write(block)
                left -= len(block)

    # ---- laptops

    def check_signature(self, method):
        h, now = self.headers, time.time()
        stamp, nonce = h.get("X-Time", ""), h.get("X-Nonce", "")
        good = stamp.isdigit() and 16 <= len(nonce) <= 64 and signature_ok(
            h.get("X-Sign"), self.boss.config["key"], "request", method, self.path, stamp, nonce,
            h.get("X-Body", ""))
        if good and abs(now - int(stamp)) < 120:
            with self.boss.guard:
                self.boss.nonces = {n: t for n, t in self.boss.nonces.items() if now - t < 300} \
                    if len(self.boss.nonces) > 5000 else self.boss.nonces
                fresh = nonce not in self.boss.nonces
                self.boss.nonces[nonce] = now
            if fresh:
                self.nonce = nonce
                return
        self.drain()
        raw = b'{"error": "Not allowed."}'
        self.headers_out(401, "application/json", len(raw), extra=[("X-Now", str(int(now)))])
        self.wfile.write(raw)
        raise ConnectionError

    def laptop(self, method, steps):
        what = steps[0] if steps else ""
        if method == "GET" and what == "hello":
            return self.reply({"farm": self.boss.config["farm"], "protocol": PROTOCOL,
                               "maker": self.boss.maker(), "version": self.boss.config["app"]["number"],
                               "addresses": self.boss.addresses()})
        if what == "incoming" and method == "GET" and len(steps) == 2:
            place = self.incoming(steps[1])
            return self.reply({"have": place.stat().st_size if place.exists() else 0})
        if what == "piece" and method == "POST" and len(steps) == 2:
            return self.piece(steps[1])
        if method == "GET" and what == "update":
            c = self.boss.config
            return self.reply(update.pack(bytes.fromhex(c["maker"]), c["farm"], c["app"]["number"]))
        if method == "GET" and what == "project" and len(steps) == 2:
            job = self.job(steps[1])
            package = self.farm.dir(job) / "package"
            if "from" in self.query:
                with open(package, "rb") as f:
                    f.seek(int(self.query["from"]))
                    return self.reply(f.read(min(int(self.query["size"]), MAX_PIECE)), kind="application/octet-stream")
            return self.send_file(package, "application/octet-stream", job["sha"])
        if method == "POST" and what == "beat":
            news = self.json_body()
            news["far"] = self.connection.getsockname()[0] in self.boss.private()
            return self.reply({**self.farm.heard(news), "version": self.boss.config["app"]["number"],
                               "addresses": self.boss.addresses()})
        if method == "POST" and what == "take":
            return self.reply(self.farm.take(self.json_body()["id"]) or {})
        if method == "POST" and what == "return":
            d = self.json_body()
            self.farm.returned(d["job"], d["frames"], d["id"], d["error"])
            return self.reply({})
        if method == "POST" and what == "bye":
            self.farm.gone(self.json_body()["id"])
            return self.reply({})
        if method == "POST" and what == "frame" and len(steps) == 3:
            return self.picture(*steps[1:])
        if method == "POST" and what == "submit":       # the button inside Blender
            return self.submit(local=False)
        raise Problem("Not found.", 404)

    def picture(self, jid, frame):
        path, _ = self.file_body(MAX_FRAME)
        try:
            job = self.farm.jobs.get(int(jid))
            if not job or frame not in job["frames"]:
                return self.reply({"used": False})      # deleted meanwhile
            if not whole_png(path):
                raise Problem("The picture arrived damaged.")
            look = self.query.get("look")
            report = {"round": int(self.query["round"]), "seconds": float(self.query["seconds"]),
                      "memory": int(self.query.get("memory") or 0), "look": look if looks.valid(look) else None}
            with self.farm.lock:
                used = job["id"] in self.farm.jobs and self.farm.arrived(
                    job, int(frame), self.query["laptop"], report, path)
                if job["state"] == "joining" and used:
                    self.boss.chores.put(("join", job))
            self.reply({"used": used})
        finally:
            Path(path).unlink(missing_ok=True)

    # ---- people

    def job(self, text):
        job = self.farm.jobs.get(int(text)) if text.isdigit() else None
        if not job:
            raise Problem("That job is gone.", 404)
        return job

    def session(self):
        match = re.search(r"(?:^|;\s*)farm=([\w-]+)", self.headers.get("Cookie", ""))
        return self.boss.sessions.get(match[1]) if match else None

    def here(self):
        return ipaddress.ip_address(self.client_address[0]).is_loopback

    def new_session(self):
        cookie = secrets.token_urlsafe(24)
        self.boss.sessions[cookie] = self.here()
        return "Set-Cookie", f"farm={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"

    def page(self, method, steps):
        files = {"": ("index.html", "text/html; charset=utf-8"),
                 "app.js": ("app.js", "text/javascript; charset=utf-8"),
                 "style.css": ("style.css", "text/css; charset=utf-8")}
        if method == "GET" and len(steps) == 1 and steps[0] in files:
            name, kind = files[steps[0]]
            return self.reply((ROOT / "web" / name).read_bytes(), kind=kind)
        if method == "GET" and steps == ["open"]:       # the one-time link from the manager's window
            extra = [("Location", "/")]
            ticket = self.query.get("ticket")
            if ticket in self.boss.tickets and self.here():
                self.boss.tickets.discard(ticket)
                extra.append(self.new_session())
            return self.reply(b"", 303, "text/plain", extra)
        if steps[0] != "api":
            raise Problem("Not found.", 404)
        if method == "POST" and self.headers.get("X-Farm") != "1":      # not sent by our page
            raise Problem("Not allowed.", 403)
        if steps == ["api", "login"] and method == "POST":
            return self.login()
        local = self.session()
        if local is None:
            raise Problem("Please sign in.", 401)
        steps = steps[1:]
        if method == "GET":
            return self.look(steps, local)
        return self.act(steps, local and self.here())

    def login(self):
        given = clean_code(self.json_body().get("password", ""))
        now = time.time()
        with self.boss.guard:
            self.boss.wrong = [t for t in self.boss.wrong if now - t < 300]
            if len(self.boss.wrong) >= 10:
                raise Problem("Too many wrong passwords. Wait five minutes.", 429)
            if not secrets.compare_digest(given, clean_code(self.boss.config["password"])):
                self.boss.wrong.append(now)
                raise Problem("That password is not right. It is shown in the manager's window.", 403)
        self.reply({}, extra=[self.new_session()])

    def look(self, steps, local):
        if steps == ["state"]:
            return self.reply({**self.farm.picture_of_everything(), "local": bool(local and self.here()),
                               "blenders": sorted(self.boss.blenders), "newest": newest(self.boss.blenders),
                               "folder": str(self.boss.folder), "alerts": self.boss.alerts.view(),
                               "unreal": sorted({v for x in self.farm.laptops.values() for v in x.get("unreal", [])})})
        if steps == ["join"]:
            key = self.boss.config["key"]
            return self.reply({"address": f"{lan_ip()}:{self.boss.port}", "port": self.boss.port,
                               "apps": self.boss.apps, "password": self.boss.config["password"],
                               "key": "-".join(key[i:i + 4] for i in range(0, len(key), 4))})
        if steps == ["laptop-app.zip"]:
            return self.reply(self.boss.laptop_app(), kind="application/zip", extra=[
                ("Content-Disposition", 'attachment; filename="laptop-render-farm.zip"')])
        if steps == ["blender-addon.zip"]:
            return self.reply(addon.pack(self.boss.invitation()), kind="application/zip", extra=[
                ("Content-Disposition", 'attachment; filename="render-farm-blender-addon.zip"')])
        if len(steps) >= 3 and steps[0] == "jobs":
            job = self.job(steps[1])
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", job["name"]).strip("_") or "video"
            if steps[2] == "video" and self.farm.video(job).exists():
                return self.send_file(self.farm.video(job), "video/mp4",
                                      download=f"{safe}.mp4" if "download" in self.query else None)
            if steps[2] == "frame" and len(steps) == 4 and steps[3].isdigit() \
                    and self.farm.picture(job, steps[3]).exists():
                return self.send_file(self.farm.picture(job, steps[3]), "image/png")
            if steps[2] == "frames.zip":
                with tempfile.TemporaryDirectory(dir=self.boss.folder) as t:
                    pack = Path(t) / "frames.zip"
                    with zipfile.ZipFile(pack, "w", zipfile.ZIP_STORED) as z:
                        for f in sorted(self.farm.pictures(job).glob("*.png")):
                            z.write(f, f.name)
                    return self.send_file(pack, "application/zip", download=f"{safe}_frames.zip")
        raise Problem("Not found.", 404)

    def number(self, name, low, high):
        text = self.query.get(name, "").strip()
        if not text:
            return None
        if not re.fullmatch(r"-?\d{1,7}", text) or not low <= int(text) <= high:
            raise Problem(f"'{name}' must be a whole number from {low} to {high}.")
        return int(text)

    def submit(self, local):
        """A new project, from the web page or from the button inside Blender. A request that
        is repeated because its answer got lost gets the same answer again."""
        once = self.query.get("once", "")[:64]
        if not once:
            return self.reply({"id": self.take_project(local)})
        with self.boss.guard:
            lane = self.boss.lane.setdefault(once, threading.Lock())
        with lane:
            if once not in self.boss.taken:
                self.boss.taken[once] = self.take_project(local)
        self.reply({"id": self.boss.taken[once]})

    def take_project(self, local):
        kind = "unreal" if self.query.get("kind") == "unreal" else "blender"
        wishes = {"start": self.number("start", 0, 1048574), "end": self.number("end", 0, 1048574),
                  "percent": self.number("percent", 1, 400), "samples": self.number("samples", 1, 100000)}
        wishes = {k: v for k, v in wishes.items() if v is not None}
        if kind == "unreal":
            wishes.update(map=self.query.get("map", "").strip(), sequence=self.query.get("sequence", "").strip(),
                          fps=self.number("fps", 1, 240) or 30, width=self.number("width", 16, 16384) or 1920,
                          height=self.number("height", 16, 16384) or 1080)
        elif self.query.get("preview") == "1":
            wishes["preview"] = True
        if self.query.get("scripts") == "1":
            if not local:
                raise Problem("Python scripts can only be allowed on the manager's own computer.", 403)
            wishes["allow_scripts"] = True
        path, sha = self.file_body()
        try:
            job = self.boss.new_job(self.query.get("name", "project.blend"), path, sha,
                                    self.query.get("blender") or newest(self.boss.blenders), wishes,
                                    self.query.get("urgent") == "1", kind)
        finally:
            Path(path).unlink(missing_ok=True)
        return job["id"]

    def sound(self, job):
        """Lay a voiceover or music under the video."""
        name = Path(self.query.get("name", ""))
        if name.suffix.lower() not in SOUNDS:
            raise Problem("Choose a sound file: " + ", ".join(x[1:] for x in SOUNDS) + ".")
        path, _ = self.file_body()
        with self.farm.lock:
            self.remove_sound(job)
            shutil.move(path, self.farm.dir(job) / f"sound{name.suffix.lower()}")
            job["sound"] = name.name[:120]
            self.rejoin(job)
        self.reply({})

    def remove_sound(self, job):
        old = self.boss.added_sound(job)
        if old:
            old.unlink()
        job.update(sound=None, sound_note="")

    def rejoin(self, job):
        """Make the video again if there already was one, or one is being made."""
        self.farm.changed = True
        if job["stage"] == "full" and job["state"] in ("done", "failed", "joining") and any(
                f["state"] == "done" for f in job["frames"].values()):
            job["state"] = "joining"
            self.boss.chores.put(("join", job))

    def act(self, steps, local):
        if steps == ["jobs"]:
            return self.submit(local)
        if len(steps) == 2 and steps[0] == "piece":
            return self.piece(steps[1])
        if len(steps) == 3 and steps[0] == "jobs" and steps[2] == "sound":
            return self.sound(self.job(steps[1]))
        data = self.json_body()
        if len(steps) == 2 and steps[0] == "alerts":
            return self.reply(self.boss.alerts.change(steps[1], data))
        if len(steps) == 3 and steps[0] == "jobs":
            job, action = self.job(steps[1]), steps[2]
            with self.farm.lock:
                state = job["state"]
                if action == "start" and state == "held" or action == "resume" and state == "paused":
                    job["state"] = "queued"
                elif action == "pause" and state == "queued":
                    job["state"] = "paused"
                elif action == "retry" and state in ("failed", "queued"):
                    self.farm.retry(job)
                elif action == "approve" and state == "previewed":
                    self.farm.approve(job)
                elif action == "urgent":
                    job["urgent"] = bool(data.get("urgent"))
                elif action == "silent":
                    self.remove_sound(job)
                    self.rejoin(job)
                elif action == "video" and state in ("done", "failed"):
                    self.rejoin(job)
                elif action == "delete":
                    self.farm.delete(job)
                else:
                    raise Problem("That is not possible right now.", 409)
                self.farm.changed = True
            return self.reply({})
        if len(steps) == 3 and steps[0] == "laptops" and steps[1] in self.farm.laptops:
            with self.farm.lock:
                if steps[2] == "remove":
                    if steps[1] in self.farm.live:
                        raise Problem("Close the laptop app there first.", 409)
                    del self.farm.laptops[steps[1]]
                elif steps[2] == "settings":
                    settings = self.farm.laptops[steps[1]]["settings"]
                    if data.get("mode") in ("idle", "always", "paused"):
                        settings["mode"] = data["mode"]
                    if type(data.get("idle_minutes")) is int and 1 <= data["idle_minutes"] <= 240:
                        settings["idle_minutes"] = data["idle_minutes"]
                    if type(data.get("hot")) is int and 50 <= data["hot"] <= 105:
                        settings["hot"] = data["hot"]
                    for name in ("battery", "cpu_only"):
                        if type(data.get(name)) is bool:
                            settings[name] = data[name]
                    if "cpu_only" in data:      # other memory counts now, so give it a new chance
                        for job in self.farm.jobs.values():
                            job["too_small"].pop(steps[1], None)
                self.farm.changed = True
            return self.reply({})
        raise Problem("Not found.", 404)


def whole_png(path):
    """Every part of the picture carries a checksum, so damage shows."""
    import zlib
    try:
        with open(path, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            while True:
                head = f.read(8)
                size, kind = int.from_bytes(head[:4], "big"), head[4:]
                if len(head) != 8 or size > MAX_FRAME:
                    return False
                if zlib.crc32(kind + f.read(size)) != int.from_bytes(f.read(4), "big"):
                    return False
                if kind == b"IEND":
                    return True
    except OSError:
        return False


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option would let another program take over the same port.
    allow_reuse_address = not WINDOWS

    def handle_error(self, request, client_address):
        pass


def elsewhere(manager):
    if manager.private():
        app = next(x["app"] for x in manager.apps if x["address"])
        return f"http://{manager.private()[0]}:{manager.port} (needs {app} on the other laptop too)"
    if manager.apps:
        return f"{manager.apps[0]['app']} is installed here, but not connected. Open it and sign in."
    return "press 'Add a laptop' on the web page to see how"


def main():
    parser = argparse.ArgumentParser(description="Share renders between laptops.")
    parser.add_argument("--folder", type=Path, default=Path.home() / "LaptopRenderFarm",
                        help="where projects, frames and videos are kept")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    log("Looking for Blender...")
    blenders = find_blenders()
    if not blenders:
        sys.exit("Blender is not installed on this computer. Install it from blender.org, then start this again.")
    try:
        server = Server(("", args.port), Handler)
    except OSError:
        sys.exit(f"Port {args.port} is in use. Is the manager already running?")
    folder = args.folder.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    for left_over in folder.glob("upload-*"):
        left_over.unlink()
    for left_over in (folder / "incoming").glob("*"):       # half files may still be completed
        if time.time() - left_over.stat().st_mtime > 7 * 86400:
            left_over.unlink()
    manager = server.manager = Manager(folder, args.port, blenders)
    for job in (manager.network_loop, manager.chores_loop, manager.clock_loop, manager.answer_lost_laptops):
        threading.Thread(target=job, daemon=True).start()

    ticket = secrets.token_urlsafe(16)
    manager.tickets.add(ticket)
    print(f"""
  Laptop Render Farm is running. Leave this window open.

  On this computer:       http://localhost:{args.port}
  On the same Wi-Fi:      http://{lan_ip()}:{args.port}
  From anywhere else:     {elsewhere(manager)}
  Password:               {manager.config['password']}

  Blender {', '.join(sorted(blenders))}. Frames and videos are kept in {folder}
""", flush=True)
    if not args.no_browser:
        webbrowser.open(f"http://localhost:{args.port}/open?ticket={ticket}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Closing.")
    manager.farm.save()
