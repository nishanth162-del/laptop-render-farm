"""Finished frames wait here, on the laptop's disk, until the manager has them.

Rendering goes on while they are sent. A dropped connection, a restart of the app or
a switched-off laptop only delays them."""
import os
import threading
import time
from urllib.parse import urlencode

from .client import Refused, Unreachable
from .common import log, read_json, replace, write_json

FULL = 60               # frames that may wait before rendering pauses
FULL_SIZE = 5 << 30


class Outbox:
    def __init__(self, folder, client, laptop):
        self.folder = folder
        self.client = client
        self.laptop = laptop
        folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.new = threading.Event()
        self.items = []
        for note in sorted(folder.glob("*.json"), key=os.path.getmtime):
            item = read_json(note)
            if item and note.with_suffix(".png").exists():
                self.items.append({**item, "file": note.with_suffix(".png")})
        if self.items:
            log(f"{len(self.items)} finished frames from last time are waiting to be sent.")

    def put(self, job, round_, frame, picture, report):
        place = self.folder / f"{job}-{round_}-{frame}.png"
        replace(picture, place)
        item = {"job": job, "round": round_, "frame": frame, "report": report}
        write_json(place.with_suffix(".json"), item)
        with self.lock:
            self.items = [x for x in self.items if x["file"] != place] + [{**item, "file": place}]
        self.new.set()

    def waiting(self):
        """What the manager should know is done already."""
        with self.lock:
            return [{"job": x["job"], "round": x["round"], "frames": [x["frame"]]} for x in self.items]

    def full(self):
        with self.lock:
            if len(self.items) >= FULL:
                return True
            files = [x["file"] for x in self.items]
        return sum(f.stat().st_size for f in files if f.exists()) > FULL_SIZE

    def drop(self, item):
        with self.lock:
            self.items = [x for x in self.items if x is not item]
        item["file"].unlink(missing_ok=True)
        item["file"].with_suffix(".json").unlink(missing_ok=True)

    def send(self, item):
        report = item["report"]
        self.client.upload(f"/api/w/frame/{item['job']}/{item['frame']}?" + urlencode({
            "laptop": self.laptop, "round": item["round"], "seconds": f"{report['seconds']:.2f}",
            "memory": report["memory"], "look": report["look"] or ""}), item["file"])

    def loop(self, quit_, online):
        """Send the frames one by one, oldest first, for as long as it takes."""
        while not quit_.is_set():
            with self.lock:
                item = self.items[0] if self.items else None
            if item is None:
                self.new.wait(0.5)
                self.new.clear()
                continue
            try:
                self.send(item)
            except Unreachable:
                until = time.monotonic() + 20
                quit_.wait(1)
                while not online() and time.monotonic() < until and not quit_.is_set():
                    quit_.wait(0.3)     # go on as soon as the manager is back
                continue
            except Refused as problem:
                if problem.status not in (400, 413):       # a full disk, say: later it may work
                    quit_.wait(30)
                    continue
                log(f"Frame {item['frame']} was refused: {problem}")
            except OSError as problem:
                log(f"Frame {item['frame']} could not be read: {problem}")
            self.drop(item)

