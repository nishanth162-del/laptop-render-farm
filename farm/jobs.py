"""The manager's memory: jobs, frames and laptops, and who renders what next.

A frame is lent to a laptop, never given away. If the laptop is taken back by its
owner, goes to sleep, or fails, the frame simply becomes free for the next one."""
import re
import shutil
import threading
import time
from pathlib import Path

from . import looks
from .common import log, read_json, remove_tree, replace, write_json

AWAY_AFTER = 25         # seconds without a word before a laptop counts as gone
AWAY_FAR = 150          # more patience over the internet, where connections come and go
GIVE_UP_FRAME = 3       # failures, on any laptops, before a frame is marked failed
GIVE_UP_LAPTOP = 3      # failures in a row before a laptop is kept off a job
PREVIEW_FRAMES = 8
SETTINGS = {"mode": "idle", "idle_minutes": 5, "battery": False, "cpu_only": False, "hot": 87}
NO_MEMORY = re.compile(r"out of (?:gpu |video |graphics |vram|memory)|out_of_memory|insufficient memory"
                       r"|failed to allocate|memory allocation|not enough memory", re.I)

NEW_JOB = {"kind": "blender", "state": "checking", "frames": {}, "warnings": [], "error": "",
           "problem": "", "streak": {}, "info": {}, "video": False, "urgent": False,
           "round": 0, "stage": "full", "range": None, "too_small": {}, "wrong": {},
           "need": 0, "measured": False, "hints": {}, "sound": None, "sound_note": ""}


def fresh(values):
    return {k: v.copy() if isinstance(v, (dict, list)) else v for k, v in values.items()}


class Farm:
    def __init__(self, folder, alert=lambda *args: None):
        self.folder = Path(folder)
        self.alert = alert      # called with (kind, subject, title, text)
        self.lock = threading.RLock()
        saved = read_json(self.folder / "state.json", {})
        self.next_id = saved.get("next_id", 1)
        self.jobs = {j["id"]: {**fresh(NEW_JOB), **j} for j in saved.get("jobs", [])}
        self.laptops = saved.get("laptops", {})
        for laptop in self.laptops.values():
            laptop["settings"] = {**SETTINGS, **laptop["settings"]}
        self.live = {}          # laptop id -> latest news from it
        self.loans = {}         # (job id, frame, laptop id) -> time it was lent
        self.stuck_since = {}
        self.changed = False
        for job in self.jobs.values():
            for n, f in job["frames"].items():      # trust the pictures, not the list
                there = self.picture(job, n).exists() and not f.get("second")
                if there != (f["state"] == "done"):
                    f["state"] = "done" if there else "todo"
            if job["state"] in ("done", "previewed") and any(
                    f["state"] == "todo" for f in job["frames"].values()):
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

    def pictures(self, job):
        return self.dir(job) / ("preview" if job["stage"] == "preview" else "frames")

    def picture(self, job, frame):
        return self.pictures(job) / f"frame_{int(frame):06d}.png"

    def video(self, job):
        return self.dir(job) / "video.mp4"

    def name(self, lid):
        return self.laptops.get(lid, {}).get("name", "Removed laptop")

    def add(self, name, blend, size, sha, blender, wishes, urgent=False, kind="blender"):
        with self.lock:
            job = {**fresh(NEW_JOB), "id": self.next_id, "name": name, "blend": blend, "size": size,
                   "sha": sha, "blender": blender, "wishes": wishes, "created": time.time(),
                   "urgent": urgent, "kind": kind}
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
            job["need"] = info.pop("memory", 0)
            job["info"] = info
            if not job["error"] and end < start:
                job["error"] = f"The last frame ({end}) comes before the first ({start})."
            if job["error"]:
                job["state"] = "broken"
            else:
                job["range"] = [start, end, info.get("step", 1)]
                self.plan(job, "preview" if wishes.get("preview") else "full")
                job["state"] = "held" if job["warnings"] else "queued"
            self.changed = True

    def plan(self, job, stage):
        """Set out the frames of the quick preview, or of the whole render."""
        start, end, step = job["range"]
        frames = list(range(start, end + 1, step))
        if stage == "preview" and len(frames) > PREVIEW_FRAMES:
            last = len(frames) - 1
            frames = [frames[round(i * last / (PREVIEW_FRAMES - 1))] for i in range(PREVIEW_FRAMES)]
        job["stage"] = stage
        job["round"] += 1       # pictures of the previous round no longer count
        job["frames"] = {str(n): {"state": "todo", "fails": 0, "bad": []} for n in frames}
        self.forget_loans(job)
        self.pictures(job).mkdir(parents=True, exist_ok=True)

    def approve(self, job):
        """The preview looks right: render everything."""
        with self.lock:
            scale = self.preview_scale(job)
            job["hints"] = {lid: p * scale for lid in self.laptops if (p := self.pace(job, lid))}
            self.plan(job, "full")
            job.update(state="queued", streak={}, problem="")
            self.changed = True

    def preview_scale(self, job):
        """How much more work a full frame is than a preview frame, roughly."""
        info, small = job["info"], self.preview_options(job)
        size = (job["wishes"].get("percent") or info.get("percent", 100)) / small["percent"]
        samples = (job["wishes"].get("samples") or info.get("samples") or 1) / (
            small.get("samples") or info.get("samples") or 1)
        return size * size * max(1, samples)

    def preview_options(self, job):
        """About 480 pixels wide, and few samples."""
        info, wishes = job["info"], job["wishes"]
        full = wishes.get("percent") or info.get("percent", 100)
        longest = max(info.get("width", 1920), info.get("height", 1080))
        samples = wishes.get("samples") or info.get("samples")
        few = 32 if info.get("engine") == "CYCLES" else 16
        return {"percent": max(1, min(full, round(48000 / longest))),
                **({"samples": min(samples, few)} if samples else {})}

    def forget_loans(self, job):
        for loan in [x for x in self.loans if x[0] == job["id"]]:
            del self.loans[loan]

    def delete(self, job):
        with self.lock:
            self.jobs.pop(job["id"], None)
            self.forget_loans(job)
            self.changed = True
        remove_tree(self.dir(job))

    def retry(self, job):
        with self.lock:
            for f in job["frames"].values():
                if f["state"] != "done":
                    f.update(state="todo", fails=0, bad=[])
            job.update(streak={}, problem="", error="", too_small={}, wrong={}, state="queued")
            self.changed = True

    # ----------------------------------------------------------------- laptops

    def heard(self, news):
        """A laptop said hello. Returns what it needs to know."""
        now = time.time()
        with self.lock:
            lid = news["id"]
            laptop = self.laptops.setdefault(lid, {"settings": dict(SETTINGS), "frames": 0, "seconds": 0})
            for key, usual in (("name", "?"), ("system", ""), ("blenders", []), ("card", None),
                               ("speed", None), ("card_memory", None), ("memory", None), ("unreal", [])):
                value = news.get(key, usual)
                if laptop.get(key, "none yet") != value:
                    laptop[key] = value
                    self.changed = True
            before = self.live.get(lid, {})
            self.live[lid] = {"at": now, "usable": news["usable"], "why": news["why"], "task": news["task"],
                              "phase": news["phase"], "heat": news.get("heat") or {},
                              "cooling": bool(news.get("cooling")), "note": news.get("note", ""),
                              "far": bool(news.get("far")), "sending": set()}
            if self.live[lid]["cooling"] and not before.get("cooling"):
                self.alert("problem", f"hot {lid}", f"{laptop['name']} is too hot",
                           "It paused and carries on once it has cooled down.")
            drop, skip = False, []
            if news["task"]:
                task = news["task"]
                job = self.jobs.get(task["job"])
                wanted = self.wanted(task)
                if task["frames"][0] not in wanted or job["state"] not in ("queued", "paused"):
                    drop = True
                else:
                    if len(wanted) > 1 and self.hand_in(job, lid):
                        wanted = wanted[:1]
                    skip = [n for n in task["frames"] if n not in wanted]
                    for n in skip:
                        self.loans.pop((job["id"], n, lid), None)
                    old = before.get("task")
                    for n in wanted:    # also covers a manager that was restarted meanwhile
                        if old and old["frames"][0] != task["frames"][0]:
                            self.loans[(job["id"], n, lid)] = now       # the next one began
                        self.loans.setdefault((job["id"], n, lid), now)
            for done in news.get("sending", []):        # rendered, and on their way to us
                for n in self.wanted(done):
                    self.loans.setdefault((done["job"], n, lid), now)
                    self.live[lid]["sending"].add((done["job"], n))
            active = [j["id"] for j in self.jobs.values()
                      if j["state"] in ("queued", "paused", "held", "previewed")]
            work = any(j["state"] == "queued" and self.fits(j, lid) for j in self.jobs.values())
            return {"settings": laptop["settings"], "work": work, "drop": drop, "skip": skip,
                    "jobs": [str(x) for x in active]}

    def wanted(self, task):
        """The frames of this work that nobody has delivered yet."""
        job = self.jobs.get(task["job"])
        return [n for n in task["frames"] if job and job["round"] == task["round"]
                and job["frames"].get(str(n), {}).get("state") == "todo"]

    def hand_in(self, job, lid):
        """A laptop with work for a while gives back the frames it has not begun when the
        job is paused, or when something more pressing waits."""
        if job["state"] == "paused":
            return True
        lent = {(x[0], x[1]) for x in self.loans}
        for other in self.in_order():
            if other is job:
                return False
            if other["state"] == "queued" and self.fits(other, lid) and any(
                    f["state"] == "todo" and (other["id"], int(n)) not in lent for n, f in other["frames"].items()):
                return True
        return False

    def gone(self, lid):
        with self.lock:
            self.live.pop(lid, None)
            for loan in [x for x in self.loans if x[2] == lid]:
                del self.loans[loan]

    def on_card(self, lid):
        laptop = self.laptops[lid]
        return laptop["card"]["kind"] != "CPU" and not laptop["settings"]["cpu_only"]

    def room(self, lid):
        """Memory a scene may use on this laptop, in MB. None if unknown."""
        laptop = self.laptops[lid]
        if self.on_card(lid):
            size = laptop.get("card_memory")
            return size and max(size - 700, size * 0.6)     # Windows and Blender need some too
        size = laptop.get("memory")
        return size and size * 0.7

    def cannot(self, job, lid):
        """Why this laptop cannot work on this job. Empty if it can."""
        laptop = self.laptops.get(lid)
        if not laptop:
            return "removed"
        if job["kind"] == "unreal":
            if job["info"].get("unreal") not in laptop.get("unreal", []):
                return f"no Unreal {job['info'].get('unreal')}"
        elif job["blender"] not in laptop["blenders"]:
            return f"no Blender {job['blender']}"
        if job["streak"].get(lid, 0) >= GIVE_UP_LAPTOP:
            return "failed several times"
        what = "graphics card" if self.on_card(lid) else "memory"
        if lid in job["too_small"]:
            return f"{what} too small"
        room = self.room(lid)
        if job["measured"] and room and job["need"] > room:
            return f"{what} too small, this scene needs {job['need'] / 1000:.1f} GB"
        # A laptop that ran out shows that the same or less is not enough elsewhere either.
        if room and self.on_card(lid) and any(room <= (self.room(x) or 0) for x in job["too_small"]
                                              if x in self.laptops and self.on_card(x)):
            return "graphics card too small"
        return ""

    def fits(self, job, lid):
        return not self.cannot(job, lid)

    # ------------------------------------------------------------------- speed

    def pace(self, job, lid):
        """Seconds this laptop really needed for a frame of this job, from its last few."""
        times = [f["seconds"] for f in job["frames"].values()
                 if f["state"] == "done" and f.get("by") == lid and "seconds" in f]
        return sum(times[-5:]) / len(times[-5:]) if times else None

    def expect(self, job, lid):
        """Seconds it will probably need. Before its first frame this comes from the speed
        test: a laptop twice as fast as another needs about half the time."""
        known = self.pace(job, lid) or job["hints"].get(lid)
        if known:
            return known
        mine = self.laptops[lid].get("speed")
        if not mine:
            return None
        work = sorted(p * self.laptops[x]["speed"] for x in self.laptops
                      if self.laptops[x].get("speed") and (p := self.pace(job, x) or job["hints"].get(x)))
        return work[len(work) // 2] / mine if work else None

    def crew(self, job, without=None):
        """Laptops at work on this job or free for it: [(expected pace, seconds until free)]."""
        now, crew = time.time(), []
        for lid, news in self.live.items():
            if lid == without or not news["usable"] or news["cooling"] or not self.fits(job, lid):
                continue
            holding = [x for x in self.loans if x[2] == lid and x[:2] not in news["sending"]]
            if any(x[0] != job["id"] for x in holding):
                continue        # busy with something else
            pace = self.expect(job, lid)
            if pace:
                spent = now - min((self.loans[x] for x in holding), default=now)
                crew.append((pace, max(pace * len(holding) - spent, pace * 0.1) if holding else 0))
        return crew

    def finish(self, job, crew):
        """Seconds until this crew has done every frame that nobody has yet."""
        if not crew:
            return None
        lent = {x[1] for x in self.loans if x[0] == job["id"]}
        left = sum(f["state"] == "todo" and int(n) not in lent for n, f in job["frames"].items())
        low, high = 0, max(busy for _, busy in crew) + min(p for p, _ in crew) * (left + 1)
        for _ in range(50):
            middle = (low + high) / 2
            if sum(max(0, int((middle - busy) / pace + 1e-6)) for pace, busy in crew) >= left:
                high = middle
            else:
                low = middle
        return max([high if left else 0] + [busy for _, busy in crew])

    def helps(self, job, lid):
        """Near the end a slow laptop can only hold things up. False if the others would
        finish everything sooner than this one finishes a single frame."""
        mine = self.expect(job, lid)
        others = self.finish(job, self.crew(job, without=lid)) if mine else None
        return others is None or mine <= others

    # --------------------------------------------------------- lending frames

    def in_order(self):
        """Quick previews first, then urgent jobs, then first come, first served."""
        return sorted(self.jobs.values(), key=lambda j: (
            j["stage"] != "preview", not j["urgent"], j["id"]))

    def should_wait(self, job, lid):
        """A scene that looks too heavy for this laptop is first tried on a bigger one."""
        if job["measured"] or not job["need"]:
            return False
        room = self.room(lid)
        return bool(room) and job["need"] > room and any(
            (self.room(x) or 0) > room and news["usable"] and self.fits(job, x)
            for x, news in self.live.items() if x != lid)

    def take(self, lid):
        """The best work for this laptop now, or None."""
        now = time.time()
        with self.lock:
            if lid not in self.live:
                return None
            for job in self.in_order():
                if job["state"] != "queued" or not self.fits(job, lid) or self.should_wait(job, lid):
                    continue
                lent = {}
                for (jid, frame, who), since in self.loans.items():
                    if jid == job["id"]:
                        lent.setdefault(str(frame), []).append((who, since))
                free = [n for n, f in job["frames"].items()
                        if f["state"] == "todo" and n not in lent and lid not in f["bad"]
                        and not self.better_elsewhere(job, f, lid)]
                if free and self.helps(job, lid):
                    return self.lend(job, self.batch(job, free, lid), lid, now)
                late = self.late(job, lid, lent, now)
                if late is not None:
                    return self.lend(job, [late], lid, now)
        return None

    def batch(self, job, free, lid):
        """Blender takes one frame at a time on the same network. Unreal starts slowly, so
        it gets a run of about ten minutes of neighbouring frames."""
        pace = self.expect(job, lid)
        if job["kind"] != "unreal":
            if not self.live[lid]["far"] or not pace:
                return [int(free[0])]
            # Over the internet, work for a while ahead, so that a dropped connection does
            # not stop the render: an hour when it is the only laptop, else five minutes.
            crew = max(1, len(self.crew(job)))
            size = min(200 if crew == 1 else 20, int((3600 if crew == 1 else 300) / pace), -(-len(free) // crew))
            return [int(n) for n in free[:max(1, size)]]
        size = min(300, max(10, round(600 / (pace or 12))))
        run = [int(free[0])]
        for n in free[1:size]:
            if int(n) != run[-1] + job["range"][2]:
                break
            run.append(int(n))
        return run

    def better_elsewhere(self, job, f, lid):
        """A frame that looked wrong is checked by a different laptop if there is one."""
        return bool(f.get("second")) and f["second"]["by"] == lid and any(
            x != lid and news["usable"] and self.fits(job, x) and x not in f["bad"]
            for x, news in self.live.items())

    def late(self, job, lid, lent, now):
        """Every frame is out. If this laptop would finish one well before the laptop
        that has it, let it try too. The first finished picture counts."""
        if job["kind"] == "unreal":
            return None
        mine = self.expect(job, lid)
        done = [f["seconds"] for f in job["frames"].values() if f["state"] == "done" and "seconds" in f]
        usual = sum(done) / len(done) if done else None
        best, longest = None, 0
        for n, holders in lent.items():
            f = job["frames"][n]
            if f["state"] != "todo" or len(holders) > 1 or holders[0][0] == lid or lid in f["bad"]:
                continue
            who, since = holders[0]
            sending = self.live.get(who, {}).get("sending", set())
            if (job["id"], int(n)) in sending:
                continue
            place = sum(h[0][0] == who and int(m) < int(n) and (job["id"], int(m)) not in sending
                        for m, h in lent.items())       # frames it does before this one
            spent = now - since
            theirs = self.expect(job, who) if who in self.laptops else None
            if theirs:
                left = theirs * (place + 1) - spent
                if not place:
                    left = max(left, -left)             # overdue counts as late
            elif place:
                left = usual or spent
            elif usual:
                left = spent if spent > usual * 1.5 else 0
            else:       # nothing to compare yet: go by the speed test, or by having a card
                slow = who in self.laptops and (
                    self.on_card(lid) and not self.on_card(who)
                    or (self.laptops[lid].get("speed") or 0) > 2 * (self.laptops[who].get("speed") or 1e9))
                left = spent if slow and spent > 20 else 0
            need = mine or usual or 0
            if left > max(need * 1.5, 2) and left > longest:
                best, longest = int(n), left
        return best

    def lend(self, job, frames, lid, now):
        for n in frames:
            self.loans[(job["id"], n, lid)] = now
        options = {k: v for k, v in job["wishes"].items()
                   if k in ("percent", "samples", "allow_scripts", "map", "sequence", "width", "height")}
        if job["stage"] == "preview":
            options.update(self.preview_options(job))
        return {"frames": frames, "round": job["round"], "job": {
            **{k: job[k] for k in ("id", "name", "kind", "blend", "sha", "size", "blender")},
            "unreal": job["info"].get("unreal"), "options": options}}

    # -------------------------------------------------------- frames coming back

    def arrived(self, job, frame, lid, report, path):
        """A finished picture. Stores it, unless somebody was faster or it looks wrong."""
        with self.lock:
            self.loans.pop((job["id"], frame, lid), None)
            f = job["frames"].get(str(frame))
            if report["round"] != job["round"] or not f or f["state"] == "done":
                return False
            replace(path, self.picture(job, frame))
            now = {"by": lid, "seconds": report["seconds"], "look": report.get("look")}
            job["streak"][lid] = 0
            job["problem"] = ""
            if report.get("memory"):
                job["need"] = max(job["need"] if job["measured"] else 0, report["memory"])
                job["measured"] = True
            laptop = self.laptops.get(lid)
            if laptop:
                laptop["frames"] += 1
                laptop["seconds"] += report["seconds"]
            f.update(now, state="done")
            if job["stage"] == "full" and now["look"]:
                self.judge(job, frame)
            self.settle(job)
            self.changed = True
            return True

    def judge(self, job, frame):
        """Send frames that look broken to be rendered once more, and settle second tries."""
        step = job["range"][2]
        f, frames = job["frames"][str(frame)], job["frames"]
        if f.get("second"):
            self.compare(job, frame)
        elif looks.black(f["look"]):
            if any(frames.get(str(n), {}).get("black") for n in (frame - step, frame + step)):
                f["black"] = True       # part of a fade that was already checked
            else:
                self.again(job, frame, "black")
        for n in (frame - step, frame, frame + step):
            f, a, b = (frames.get(str(x), {}) for x in (n, n - step, n + step))
            if (all(x.get("state") == "done" and x.get("look") for x in (f, a, b))
                    and not f.get("checked") and looks.odd_one_out(a["look"], f["look"], b["look"])):
                self.again(job, n, "unlike the frames around it")

    def again(self, job, frame, why):
        f = job["frames"][str(frame)]
        f["second"] = {"by": f["by"], "look": f["look"], "seconds": f["seconds"], "why": why}
        f["state"] = "todo"
        f["checked"] = True
        replace(self.picture(job, frame), self.first_try(job, frame))
        log(f"{job['name']}: frame {frame} is {why}. Rendering it once more to be sure.")

    def first_try(self, job, frame):
        return self.pictures(job) / f"frame_{int(frame):06d}.first"

    def compare(self, job, frame):
        """Two laptops rendered this frame. Keep the picture that is right."""
        f = job["frames"][str(frame)]
        first = f.pop("second")
        f["checked"] = True
        step = job["range"][2]
        same = looks.distance(first["look"], f["look"]) < 0.04
        around = [x["look"] for n in (frame - step, frame + step)
                  if (x := job["frames"].get(str(n), {})).get("state") == "done" and x.get("look")]
        if same:
            if looks.black(f["look"]):
                f["black"] = True
        else:
            keep_first = around and first["why"] != "black" and (
                sum(looks.distance(first["look"], x) for x in around)
                < sum(looks.distance(f["look"], x) for x in around))
            wrong = f["by"] if keep_first else first["by"]
            f["fixed"] = f"{first['why']} on {self.name(wrong)}"
            job["wrong"][wrong] = job["wrong"].get(wrong, 0) + 1
            if job["wrong"][wrong] >= GIVE_UP_LAPTOP:
                job["streak"][wrong] = GIVE_UP_LAPTOP
            if keep_first:
                replace(self.first_try(job, frame), self.picture(job, frame))
                f.update({k: first[k] for k in ("by", "look", "seconds")})
        self.first_try(job, frame).unlink(missing_ok=True)

    def returned(self, jid, frames, lid, error):
        with self.lock:
            for frame in frames:
                self.loans.pop((jid, frame, lid), None)
            job = self.jobs.get(jid)
            f = job["frames"].get(str(frames[0])) if job and frames else None
            if not error or not f or f["state"] != "todo":
                return
            name = self.name(lid)
            self.changed = True
            if NO_MEMORY.search(error) and lid in self.laptops:
                job["too_small"][lid] = True
                log(f"{job['name']}: too big for {name}. Other laptops carry on.")
                return
            f["fails"] += 1
            f["bad"].append(lid)
            f["error"] = error
            job["streak"][lid] = job["streak"].get(lid, 0) + 1
            log(f"{job['name']}: frame {frames[0]} failed on {name}")
            job["problem"] = f"{name}, frame {frames[0]}: {error}"
            if f["fails"] >= GIVE_UP_FRAME:
                f["state"] = "failed"
            self.settle(job)

    def settle(self, job):
        states = {f["state"] for f in job["frames"].values()}
        if "todo" in states or job["state"] not in ("queued", "paused"):
            return
        if "failed" in states:
            job["state"] = "failed"
            self.alert("problem", f"job {job['id']}", f"{job['name']}: some frames failed",
                       "Open the render farm page to see why.")
        elif job["stage"] == "preview":
            job["state"] = "previewed"
            self.alert("finished", f"job {job['id']}", f"{job['name']}: preview ready",
                       "Have a look, then start the full render.")
        else:
            job["state"] = "joining"

    def tick(self):
        """Every couple of seconds: notice laptops that vanished and jobs that are stuck."""
        now = time.time()
        with self.lock:
            for lid in [x for x, news in self.live.items()
                        if now - news["at"] > (AWAY_FAR if news["far"] else AWAY_AFTER)]:
                name = self.name(lid)
                if any(x[2] == lid for x in self.loans):
                    self.alert("problem", f"gone {lid}", f"{name} dropped out",
                               "Its frame goes to another laptop.")
                log(f"{name} is gone. Its frame goes to another laptop.")
                self.gone(lid)
            # A loan the laptop does not know about means the answer got lost on the way.
            for loan, since in list(self.loans.items()):
                news = self.live.get(loan[2])
                task = news and news["task"]
                if not news or (now - since > 15 and news["at"] > since + 10 and loan[:2] not in news["sending"]
                                and not (task and task["job"] == loan[0] and loan[1] in task["frames"])):
                    del self.loans[loan]
            for job in self.jobs.values():
                why = self.stuck(job)
                if not why or why.startswith("Waiting"):
                    self.stuck_since.pop(job["id"], None)
                elif now - self.stuck_since.setdefault(job["id"], now) > 120:
                    self.stuck_since[job["id"]] = float("inf")      # say it once
                    self.alert("problem", f"job {job['id']}", f"{job['name']} is stuck", why)

    # ------------------------------------------------------------ the web page

    def stuck(self, job):
        """Why nobody can work on a queued job, in plain words. Empty if somebody can."""
        if job["state"] != "queued" or any(x[0] == job["id"] for x in self.loans):
            return ""
        if not self.live:
            return "No laptop is connected."
        reasons = {x: self.cannot(job, x) for x in self.live}
        able = [x for x, why in reasons.items() if not why]
        if not able:
            if any("too small" in why for why in reasons.values()):
                return ("This scene is too big for every connected laptop that could render it. Tick Processor "
                        "only for a laptop with plenty of normal memory, or make the textures smaller.")
            if all(why.startswith("no ") for why in reasons.values()):
                program = f"Unreal {job['info'].get('unreal')}" if job["kind"] == "unreal" \
                    else f"Blender {job['blender']}"
                return f"This job needs {program} and no connected laptop has it."
        if not any(f["state"] == "todo" and x not in f["bad"] for x in able for f in job["frames"].values()):
            return "Every connected laptop failed on this job. Fix the cause, then press Try again."
        if not any(self.live[x]["usable"] for x in able):
            return "Waiting for a laptop to be free."
        if all(self.should_wait(job, x) for x in able if self.live[x]["usable"] and not self.live[x]["task"]):
            return "Waiting for a bigger laptop to try it first, because this scene looks heavy." if any(
                self.live[x]["usable"] and not self.live[x]["task"] for x in able) else ""
        return ""

    def job_view(self, job, before):
        frames = job["frames"]
        done = [int(n) for n, f in frames.items() if f["state"] == "done"]
        shares = {}
        for f in frames.values():
            if f["state"] == "done":
                name = self.name(f.get("by"))
                shares[name] = shares.get(name, 0) + 1
        left = self.finish(job, self.crew(job)) if job["state"] == "queued" else None
        full = None
        if job["state"] == "previewed":     # what would the whole render take?
            scale = self.preview_scale(job)
            speeds = [1 / (p * scale) for x in self.live if self.fits(job, x) and (p := self.expect(job, x))]
            full = len(range(job["range"][0], job["range"][1] + 1, job["range"][2])) / sum(speeds) \
                if speeds else None
        return {
            **{k: job[k] for k in ("id", "name", "kind", "state", "stage", "round", "blender", "warnings",
                                   "error", "problem", "info", "wishes", "video", "urgent", "sound", "sound_note")},
            "need": job["need"] if job["measured"] else None,
            "total": len(frames), "done": len(done), "latest": max(done) if done else None,
            "previews": sorted(done) if job["stage"] == "preview" else [],
            "failed": {n: f.get("error", "") for n, f in frames.items() if f["state"] == "failed"},
            "fixed": {n: f["fixed"] for n, f in frames.items() if f.get("fixed")},
            "black": [int(n) for n, f in frames.items() if f.get("black")],
            "checking": [int(n) for n, f in frames.items() if f.get("second")],
            "helpers": len({x[2] for x in self.loans if x[0] == job["id"]}),
            "left": left + before if left is not None and before is not None else None, "own_left": left,
            "full": full, "stuck": self.stuck(job), "shares": shares,
            "skipped": {self.name(x): why for x in self.live if (why := self.cannot(job, x))}
            if job["state"] in ("queued", "held", "paused", "previewed") else {}}

    def picture_of_everything(self):
        now = time.time()
        with self.lock:
            jobs, before = [], 0
            for job in self.in_order():
                view = self.job_view(job, before)
                own = view.pop("own_left")
                if job["state"] == "queued":
                    before = before + own if before is not None and own is not None else None
                jobs.append(view)
            jobs.sort(key=lambda j: -j["id"])
            laptops = []
            slowest = min((x["speed"] for x in self.laptops.values() if x.get("speed")), default=None)
            for lid, laptop in self.laptops.items():
                news = self.live.get(lid)
                task = None
                if news and news["task"] and news["task"]["job"] in self.jobs:
                    t = news["task"]
                    task = {"job": self.jobs[t["job"]]["name"], "frame": t["frames"][0], "phase": news["phase"],
                            "seconds": now - self.loans.get((t["job"], t["frames"][0], lid), now)}
                laptops.append({
                    "id": lid, **{k: laptop.get(k) for k in (
                        "name", "system", "blenders", "card", "settings", "frames", "seconds",
                        "card_memory", "memory", "unreal")},
                    "speed": laptop["speed"] / slowest if laptop.get("speed") else None,
                    "online": bool(news), "usable": bool(news and news["usable"]),
                    "heat": news["heat"] if news else {}, "cooling": bool(news and news["cooling"]),
                    "note": news["note"] if news else "", "far": bool(news and news["far"]),
                    "sending": len(news["sending"]) if news else 0,
                    "why": news["why"] if news else "Not connected", "task": task})
            laptops.sort(key=lambda x: (not x["online"], x["name"].lower()))
        return {"jobs": jobs, "laptops": laptops,
                "free_disk": shutil.disk_usage(self.folder).free}
