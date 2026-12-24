"""The manager's memory: jobs, frames and laptops, and who renders what next.

A frame is lent to a laptop, never given away. If the laptop is taken back by its
owner, goes to sleep, or fails, the frame simply becomes free for the next one."""
import shutil
import threading
import time
from pathlib import Path

from .common import log, read_json, remove_tree, write_json

AWAY_AFTER = 25         # seconds without a word before a laptop counts as gone
GIVE_UP_FRAME = 3       # failures, on any laptops, before a frame is marked failed
GIVE_UP_LAPTOP = 3      # failures in a row before a laptop is kept off a job
SETTINGS = {"mode": "idle", "idle_minutes": 5, "battery": False, "cpu_only": False}


class Farm:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.lock = threading.RLock()
        saved = read_json(self.folder / "state.json", {})
        self.next_id = saved.get("next_id", 1)
        self.jobs = {j["id"]: j for j in saved.get("jobs", [])}
        self.laptops = saved.get("laptops", {})
        self.live = {}      # laptop id -> latest news from it
        self.loans = {}     # (job id, frame, laptop id) -> time it was lent
        self.changed = False
        for job in self.jobs.values():
            for n, f in job["frames"].items():      # trust the pictures, not the list
                there = self.picture(job, n).exists()
                if there != (f["state"] == "done"):
                    f["state"] = "done" if there else "todo"
            if job["state"] == "done" and any(f["state"] == "todo" for f in job["frames"].values()):
                job["state"] = "queued"
            if job["frames"]:
                self.settle(job)

    # ------------------------------------------------------------- bookkeeping

    def save(self):
        with self.lock:
            if not self.changed:
                return
            self.changed = False
            write_json(self.folder / "state.json", {
                "next_id": self.next_id, "jobs": list(self.jobs.values()), "laptops": self.laptops})

    def dir(self, job):
        return self.folder / "jobs" / str(job["id"])

    def picture(self, job, frame):
        return self.dir(job) / "frames" / f"frame_{int(frame):06d}.png"

    def video(self, job):
        return self.dir(job) / "video.mp4"

    def add(self, name, blend, size, sha, blender, wishes):
        with self.lock:
            job = {"id": self.next_id, "name": name, "blend": blend, "size": size, "sha": sha,
                   "blender": blender, "wishes": wishes, "state": "checking", "created": time.time(),
                   "frames": {}, "warnings": [], "error": "", "problem": "", "streak": {},
                   "info": {}, "video": False}
            self.next_id += 1
            self.jobs[job["id"]] = job
            self.changed = True
            return job

    def checked(self, job, info):
        """The project was read. Decide which frames to render."""
        with self.lock:
            wishes = job["wishes"]
            start = wishes.get("start", info.get("start", 1))
            end = wishes.get("end", info.get("end", 1))
            job["warnings"] = info.pop("warnings", [])
            job["error"] = info.pop("error", "")
            job["info"] = info
            if not job["error"] and end < start:
                job["error"] = f"The last frame ({end}) comes before the first ({start})."
            if job["error"]:
                job["state"] = "broken"
            else:
                job["frames"] = {str(n): {"state": "todo", "fails": 0, "bad": []}
                                 for n in range(start, end + 1, info.get("step", 1))}
                job["state"] = "held" if job["warnings"] else "queued"
            self.changed = True

    def delete(self, job):
        with self.lock:
            self.jobs.pop(job["id"], None)
            for loan in [x for x in self.loans if x[0] == job["id"]]:
                del self.loans[loan]
            self.changed = True
        remove_tree(self.dir(job))

    def retry(self, job):
        with self.lock:
            for f in job["frames"].values():
                if f["state"] != "done":
                    f.update(state="todo", fails=0, bad=[])
            job.update(streak={}, problem="", error="")
            job["state"] = "queued"
            self.changed = True

    # ----------------------------------------------------------------- laptops

    def heard(self, news):
        """A laptop said hello. Returns what it needs to know."""
        now = time.time()
        with self.lock:
            lid = news["id"]
            laptop = self.laptops.setdefault(lid, {"settings": dict(SETTINGS), "frames": 0, "seconds": 0})
            for key in ("name", "system", "blenders", "card"):
                if laptop.get(key) != news[key]:
                    laptop[key] = news[key]
                    self.changed = True
            self.live[lid] = {"at": now, "usable": news["usable"], "why": news["why"],
                              "task": news["task"], "phase": news["phase"]}
            drop = False
            if news["task"]:
                jid, frame = news["task"]
                job = self.jobs.get(jid)
                f = job["frames"].get(str(frame)) if job else None
                if not f or f["state"] != "todo" or job["state"] not in ("queued", "paused"):
                    drop = True
                else:       # also covers a manager that was restarted meanwhile
                    self.loans.setdefault((jid, frame, lid), now)
            active = [j["id"] for j in self.jobs.values() if j["state"] in ("queued", "paused", "held")]
            work = any(j["state"] == "queued" and self.fits(j, lid) for j in self.jobs.values())
            return {"settings": laptop["settings"], "work": work, "drop": drop, "jobs":
                    [str(x) for x in active]}

    def gone(self, lid):
        with self.lock:
            self.live.pop(lid, None)
            for loan in [x for x in self.loans if x[2] == lid]:
                del self.loans[loan]

    def fits(self, job, lid):
        """May this laptop work on this job at all?"""
        laptop = self.laptops.get(lid)
        return bool(laptop) and job["blender"] in laptop["blenders"] \
            and job["streak"].get(lid, 0) < GIVE_UP_LAPTOP

    # --------------------------------------------------------- lending frames

    def pace(self, job, lid):
        """Seconds this laptop needs for a frame of this job, from its last few."""
        times = [f["seconds"] for f in job["frames"].values()
                 if f["state"] == "done" and f.get("by") == lid and "seconds" in f]
        return sum(times[-5:]) / len(times[-5:]) if times else None

    def take(self, lid):
        """The best frame for this laptop now, or None."""
        now = time.time()
        with self.lock:
            if lid not in self.live:
                return None
            for job in sorted(self.jobs.values(), key=lambda j: j["id"]):
                if job["state"] != "queued" or not self.fits(job, lid):
                    continue
                lent = {}
                for (jid, frame, who), since in self.loans.items():
                    if jid == job["id"]:
                        lent.setdefault(str(frame), []).append((who, since))
                for n, f in job["frames"].items():
                    if f["state"] == "todo" and n not in lent and lid not in f["bad"]:
                        return self.lend(job, int(n), lid, now)
                late = self.late(job, lid, lent, now)
                if late is not None:
                    return self.lend(job, late, lid, now)
        return None

    def late(self, job, lid, lent, now):
        """Every frame is out. If this laptop would finish one well before the laptop
        that has it, let it try too. The first finished picture counts."""
        mine = self.pace(job, lid)
        done = [f["seconds"] for f in job["frames"].values() if f["state"] == "done" and "seconds" in f]
        usual = sum(done) / len(done) if done else None
        fast = self.laptops[lid]["card"]["kind"] != "CPU" and not self.laptops[lid]["settings"]["cpu_only"]
        best, longest = None, 0
        for n, holders in lent.items():
            f = job["frames"][n]
            if f["state"] != "todo" or len(holders) > 1 or holders[0][0] == lid or lid in f["bad"]:
                continue
            who, since = holders[0]
            spent = now - since
            theirs = self.pace(job, who)
            if theirs:
                left = max(theirs - spent, spent - theirs)      # overdue counts as late
            elif usual:
                left = spent if spent > usual * 1.5 else 0
            else:       # nothing to compare yet: a graphics card beats a processor
                slow = self.laptops.get(who, {}).get("card", {}).get("kind") == "CPU"
                left = spent if fast and slow and spent > 20 else 0
            need = mine or usual or 0
            if left > max(need * 1.5, 2) and left > longest:
                best, longest = int(n), left
        return best

    def lend(self, job, frame, lid, now):
        self.loans[(job["id"], frame, lid)] = now
        return {"frame": frame, "job": {
            "id": job["id"], "name": job["name"], "blend": job["blend"], "sha": job["sha"],
            "size": job["size"], "blender": job["blender"],
            "options": {k: v for k, v in job["wishes"].items()
                        if k in ("percent", "samples", "allow_scripts")}}}

    # -------------------------------------------------------- frames coming back

    def finished(self, job, frame, lid, seconds):
        """A picture arrived and is stored. Returns False if someone was faster."""
        with self.lock:
            self.loans.pop((job["id"], frame, lid), None)
            f = job["frames"][str(frame)]
            if f["state"] == "done":
                return False
            f.update(state="done", by=lid, seconds=seconds)
            job["streak"][lid] = 0
            job["problem"] = ""
            laptop = self.laptops.get(lid)
            if laptop:
                laptop["frames"] += 1
                laptop["seconds"] += seconds
            self.settle(job)
            self.changed = True
            return True

    def returned(self, jid, frame, lid, error):
        with self.lock:
            self.loans.pop((jid, frame, lid), None)
            job = self.jobs.get(jid)
            f = job["frames"].get(str(frame)) if job else None
            if not error or not f or f["state"] != "todo":
                return
            f["fails"] += 1
            f["bad"].append(lid)
            f["error"] = error
            job["streak"][lid] = job["streak"].get(lid, 0) + 1
            name = self.laptops.get(lid, {}).get("name", "A laptop")
            log(f"{job['name']}: frame {frame} failed on {name}")
            job["problem"] = f"{name}, frame {frame}: {error}"
            if f["fails"] >= GIVE_UP_FRAME:
                f["state"] = "failed"
            self.settle(job)
            self.changed = True

    def settle(self, job):
        states = {f["state"] for f in job["frames"].values()}
        if "todo" not in states and job["state"] in ("queued", "paused"):
            job["state"] = "failed" if "failed" in states else "joining"

    def tick(self):
        """Every couple of seconds: notice laptops that vanished."""
        now = time.time()
        with self.lock:
            for lid in [x for x, news in self.live.items() if now - news["at"] > AWAY_AFTER]:
                log(f"{self.laptops[lid]['name']} is gone. Its frame goes to another laptop.")
                self.gone(lid)
            # A loan the laptop does not know about means the answer got lost on the way.
            for loan, since in list(self.loans.items()):
                news = self.live.get(loan[2])
                if not news or (now - since > 15 and news["at"] > since + 10
                                and news["task"] != [loan[0], loan[1]]):
                    del self.loans[loan]

    # ------------------------------------------------------------ the web page

    def stuck(self, job):
        """Why nobody can work on a queued job, in plain words. Empty if somebody can."""
        if job["state"] != "queued" or any(x[0] == job["id"] for x in self.loans):
            return ""
        if not self.live:
            return "No laptop is connected."
        able = [x for x in self.live if job["blender"] in self.laptops[x]["blenders"]]
        if not able:
            return f"This job needs Blender {job['blender']} and no connected laptop has it."
        able = [x for x in able if self.fits(job, x)]
        if not any(f["state"] == "todo" and x not in f["bad"] for x in able for f in job["frames"].values()):
            return "Every connected laptop failed on this job. Fix the cause, then press Try again."
        if not any(self.live[x]["usable"] for x in able):
            return "Waiting for a laptop to be free."
        return ""

    def picture_of_everything(self):
        now = time.time()
        with self.lock:
            jobs = []
            for job in sorted(self.jobs.values(), key=lambda j: -j["id"]):
                frames = job["frames"]
                done = [int(n) for n, f in frames.items() if f["state"] == "done"]
                failed = {n: f.get("error", "") for n, f in frames.items() if f["state"] == "failed"}
                helpers = {x[2] for x in self.loans if x[0] == job["id"]}
                paces = [self.pace(job, x) for x in helpers]
                speed = sum(1 / p for p in paces if p)
                left = len(frames) - len(done) - len(failed)
                shares = {}
                for f in frames.values():
                    if f["state"] == "done":
                        name = self.laptops.get(f.get("by"), {}).get("name", "Removed laptop")
                        shares[name] = shares.get(name, 0) + 1
                jobs.append({
                    **{k: job[k] for k in ("id", "name", "state", "blender", "warnings", "error",
                                           "problem", "info", "wishes", "video")},
                    "total": len(frames), "done": len(done), "failed": failed,
                    "latest": max(done) if done else None, "helpers": len(helpers),
                    "left": left / speed if speed and job["state"] == "queued" else None,
                    "stuck": self.stuck(job), "shares": shares})
            laptops = []
            for lid, laptop in self.laptops.items():
                news = self.live.get(lid)
                task = None
                if news and news["task"] and news["task"][0] in self.jobs:
                    jid, frame = news["task"]
                    task = {"job": self.jobs[jid]["name"], "frame": frame, "phase": news["phase"],
                            "seconds": now - self.loans.get((jid, frame, lid), now)}
                laptops.append({"id": lid, **{k: laptop[k] for k in (
                    "name", "system", "blenders", "card", "settings", "frames", "seconds")},
                    "online": bool(news), "usable": bool(news and news["usable"]),
                    "why": news["why"] if news else "Not connected", "task": task})
            laptops.sort(key=lambda x: (not x["online"], x["name"].lower()))
        return {"jobs": jobs, "laptops": laptops,
                "free_disk": shutil.disk_usage(self.folder).free}
