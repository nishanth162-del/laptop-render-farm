"""Fast checks that need no Blender: who gets which frame, and who is let in."""
import http.client
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from farm import (addon, client, common, ed25519, hardware, idle, jobs, looks, manager, network, outbox,  # noqa: E402
                  unreal, update, worker)

GPU, CPU = {"kind": "OPTIX", "names": ["Card"]}, {"kind": "CPU", "names": []}




def look(light, top=None):
    """A picture summary with the same brightness everywhere."""
    return f"{light if top is None else top:02x}" + f"{light:02x}" * 40


class Scheduling(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.alerts = []
        self.farm = jobs.Farm(temp.name, lambda *a: self.alerts.append(a[2]))
        self.now = 1000.0
        clock = mock.patch.object(jobs.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def job(self, last=3, urgent=False, info=None, **wishes):
        job = self.farm.add("film", "film.blend", 1, "0" * 64, "5.0", wishes, urgent)
        self.farm.checked(job, {"start": 1, "end": last, "step": 1, "fps": 24, "fps_base": 1, "width": 1920,
                                "height": 1080, "percent": 100, "engine": "CYCLES", "samples": 256, **(info or {})})
        return job

    def beat(self, lid, task=None, card=GPU, blenders=("5.0",), usable=True, **more):
        if task:
            task = {"job": task[0], "round": 1, "frames": list(task[1:])}
        return self.farm.heard({"id": lid, "name": lid, "system": "x", "blenders": list(blenders),
                                "card": card, "usable": usable, "why": "", "task": task, "phase": "", **more})

    def take(self, lid):
        order = self.farm.take(lid)
        return order and order["frames"][0]

    def finish(self, job, frame, lid, seconds, look=None, memory=0, round=None):
        path = self.farm.folder / "arrived.png"
        path.write_bytes(lid.encode())
        return self.farm.arrived(job, frame, lid, {"round": round or job["round"], "seconds": seconds,
                                                   "look": look, "memory": memory}, path)

    def fail(self, job, lid, error):
        self.farm.returned(job["id"], [self.take(lid)], lid, error)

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
        self.assertEqual(self.alerts, ["a dropped out"])

    def test_owner_back_is_not_a_failure(self):
        job = self.job(1)
        self.beat("a")
        self.take("a")
        self.farm.returned(job["id"], [1], "a", None)
        self.assertEqual(job["frames"]["1"]["fails"], 0)
        self.assertEqual(self.take("a"), 1)
        self.assertEqual(self.alerts, [])

    # ---- sharing by what each laptop can do

    def test_slow_laptop_gets_no_frame_it_would_finish_last(self):
        job = self.job(10)
        self.beat("fast"), self.beat("slow", card=CPU)
        self.take("fast"), self.take("slow")
        self.finish(job, 1, "fast", 10)
        self.finish(job, 2, "slow", 60)
        self.assertEqual(self.take("fast"), 3)
        self.assertEqual(self.take("slow"), 4)          # seven more would take the fast one 70 s
        self.finish(job, 4, "slow", 60)
        self.finish(job, 3, "fast", 10)
        for n in (5, 6):
            self.assertEqual(self.take("fast"), n)
            self.finish(job, n, "fast", 10)
        self.assertEqual(self.take("fast"), 7)
        self.assertIsNone(self.take("slow"))            # the fast one is done in 40 s
        self.farm.gone("fast")
        self.assertEqual(self.take("slow"), 7)          # alone again, so it helps

    def test_speed_test_counts_before_the_first_frame(self):
        job = self.job(4)
        self.beat("fast", speed=100.0), self.beat("slow", speed=2.0, card=CPU)
        self.assertEqual(self.take("fast"), 1)
        self.finish(job, 1, "fast", 10)
        self.assertEqual(self.farm.expect(job, "slow"), 500)
        self.assertEqual(self.take("fast"), 2)
        self.assertIsNone(self.take("slow"))

    def test_slow_laptop_goes_to_the_next_job_instead(self):
        first, second = self.job(3), self.job(3)
        self.beat("fast", speed=100.0), self.beat("slow", speed=2.0, card=CPU)
        self.take("fast")
        self.finish(first, 1, "fast", 10)
        self.take("fast")
        order = self.farm.take("slow")
        self.assertEqual(order["job"]["id"], second["id"])

    def test_heavy_scene_skips_small_cards(self):
        job = self.job(6)
        self.beat("big", card_memory=12288), self.beat("small", card_memory=4096)
        self.assertEqual(self.take("big"), 1)
        self.assertEqual(self.take("small"), 2)         # nobody knows yet
        self.finish(job, 1, "big", 10, memory=7000)
        self.finish(job, 2, "small", 10)
        self.assertIsNone(self.take("small"))
        self.assertIn("needs 7.0 GB", self.farm.cannot(job, "small"))
        self.assertFalse(self.beat("small", card_memory=4096)["work"])
        self.assertEqual(self.take("big"), 3)

    def test_scene_that_looks_heavy_is_tried_on_the_big_card_first(self):
        job = self.job(6, info={"memory": 6000})
        self.beat("small", card_memory=4096)
        self.beat("big", card_memory=12288)
        self.assertIsNone(self.take("small"))
        self.assertEqual(self.farm.stuck(job), "")
        self.farm.live["big"]["task"] = {"job": 99, "round": 1, "frames": [1]}
        self.assertIn("bigger laptop", self.farm.stuck(job))
        self.assertEqual(self.take("big"), 1)
        self.finish(job, 1, "big", 10, memory=2000)     # the guess was too high
        self.assertEqual(self.take("small"), 2)

    def test_running_out_of_memory_is_the_laptops_problem(self):
        job = self.job(6)
        self.beat("small", card_memory=4096), self.beat("tiny", card_memory=2048), self.beat("big", card_memory=8192)
        self.fail(job, "small", "CUDA error: Out of memory in cuMemAlloc")
        self.assertEqual(job["frames"]["1"]["fails"], 0)
        self.assertIsNone(self.take("small"))
        self.assertIsNone(self.take("tiny"))            # even less memory
        self.assertEqual(self.take("big"), 1)
        self.farm.gone("big")
        self.assertIn("too big", self.farm.stuck(job))
        self.farm.laptops["small"]["settings"]["cpu_only"] = True
        job["too_small"].clear()
        self.assertEqual(self.take("small"), 1)

    def test_hot_laptop_is_reported_and_not_counted_on(self):
        job = self.job(5)
        self.beat("hot"), self.beat("slow", card=CPU)
        self.take("hot"), self.take("slow")
        self.finish(job, 1, "hot", 10)
        self.finish(job, 2, "slow", 300)
        self.assertEqual(self.take("hot"), 3)
        self.assertIsNone(self.take("slow"))
        self.beat("hot", [job["id"], 3], cooling=True)
        self.assertEqual(self.alerts, ["hot is too hot"])
        self.assertEqual(self.take("slow"), 4)

    def test_fast_laptop_rescues_a_slow_last_frame(self):
        job = self.job(3)
        self.beat("fast"), self.beat("slow", card=CPU)
        self.assertEqual(self.take("slow"), 1)
        for n in (2, 3):
            self.assertEqual(self.take("fast"), n)
            self.finish(job, n, "fast", 10)
        self.assertIsNone(self.take("fast"))
        self.now += 21
        self.assertEqual(self.take("fast"), 1)              # both try, the first one counts
        self.assertTrue(self.finish(job, 1, "fast", 10))
        self.assertTrue(self.beat("slow", [job["id"], 1], CPU)["drop"])
        self.assertFalse(self.finish(job, 1, "slow", 300))
        self.assertEqual(self.farm.picture(job, 1).read_bytes(), b"fast")
        self.assertEqual(job["state"], "joining")

    def test_single_picture_moves_to_the_graphics_card(self):
        self.job(1)
        self.beat("slow", card=CPU), self.beat("fast")
        self.assertEqual(self.take("slow"), 1)
        self.assertIsNone(self.take("fast"))
        self.now += 21
        self.assertEqual(self.take("fast"), 1)

    def test_time_left(self):
        job = self.job(11)
        self.beat("a"), self.beat("b")
        self.take("a"), self.take("b")
        self.finish(job, 1, "a", 10), self.finish(job, 2, "b", 20)
        # Nine frames: a does six in 60 s, b three in 60 s.
        self.assertAlmostEqual(self.farm.finish(job, self.farm.crew(job)), 60, delta=0.5)
        later = self.job(5)
        self.assertIsNone(next(j for j in self.farm.picture_of_everything()["jobs"]
                               if j["id"] == later["id"])["left"])

    # ---- urgent jobs and previews

    def test_urgent_goes_first(self):
        self.job(3)
        urgent = self.job(3, urgent=True)
        self.beat("a")
        self.assertEqual(self.farm.take("a")["job"]["id"], urgent["id"])

    def test_preview_then_everything(self):
        self.job(3, urgent=True)
        job = self.job(240, preview=True)
        self.assertEqual(sorted(map(int, job["frames"])), [1, 35, 69, 103, 138, 172, 206, 240])
        self.beat("a")
        order = self.farm.take("a")
        self.assertEqual((order["job"]["id"], order["job"]["options"]), (job["id"], {"percent": 25, "samples": 32}))
        for n in list(job["frames"]):
            self.finish(job, int(n), "a", 2, look=look(0))
        self.assertEqual(job["state"], "previewed")     # a preview is not judged
        self.assertEqual(self.alerts, ["film: preview ready"])
        self.assertAlmostEqual(self.farm.job_view(job, 0)["full"], 240 * 2 * 16 * 8)
        old = job["round"]
        self.farm.approve(job)
        self.assertEqual((job["state"], len(job["frames"])), ("queued", 240))
        self.assertFalse(self.finish(job, 1, "a", 2, round=old))    # a late preview picture
        self.assertEqual(job["frames"]["1"]["state"], "todo")
        self.assertEqual(self.farm.expect(job, "a"), 256)
        job["urgent"] = True
        self.assertEqual(self.farm.lend(job, [1], "a", self.now)["job"]["options"], {})

    # ---- frames that look wrong

    def test_black_frame_is_rendered_again_elsewhere(self):
        job = self.job(3)
        self.beat("bad"), self.beat("good")
        self.assertEqual(self.take("bad"), 1)
        self.assertTrue(self.finish(job, 1, "bad", 1, look(0)))
        self.assertEqual(self.take("bad"), 2)
        self.assertEqual(self.take("good"), 1)
        self.finish(job, 1, "good", 1, look(90))
        self.assertEqual(job["frames"]["1"]["fixed"], "black on bad")
        self.assertEqual(self.farm.picture(job, 1).read_bytes(), b"good")
        self.assertEqual(list(self.farm.pictures(job).glob("*.first")), [])

    def test_real_fade_from_black_is_kept(self):
        job = self.job(4)
        self.beat("a")
        self.take("a"), self.finish(job, 1, "a", 1, look(0))
        self.assertEqual(self.take("a"), 1)             # alone, so it checks its own frame
        self.finish(job, 1, "a", 1, look(0))
        self.assertTrue(job["frames"]["1"]["black"])
        for n in (2, 3):
            self.assertEqual(self.take("a"), n)
            self.finish(job, n, "a", 1, look(0))        # no second render for each of them
        self.take("a"), self.finish(job, 4, "a", 1, look(60))
        self.assertEqual(job["state"], "joining")

    def test_odd_frame_is_checked_and_the_right_one_kept(self):
        job = self.job(3)
        self.beat("a"), self.beat("b")
        self.finish(job, 1, "a", 1, look(100)), self.finish(job, 3, "a", 1, look(104))
        self.finish(job, 2, "b", 1, look(240))
        self.assertEqual(job["state"], "queued")
        self.assertIsNone(self.take("b"))
        self.assertEqual(self.take("a"), 2)
        self.finish(job, 2, "a", 1, look(102))
        self.assertIn("on b", job["frames"]["2"]["fixed"])
        self.assertEqual(job["state"], "joining")

    def test_real_flash_is_kept(self):
        job = self.job(3)
        self.beat("a"), self.beat("b")
        self.finish(job, 1, "a", 1, look(100)), self.finish(job, 3, "a", 1, look(104))
        self.finish(job, 2, "b", 1, look(240))
        self.finish(job, 2, "a", 1, look(241))
        self.assertNotIn("fixed", job["frames"]["2"])
        self.assertEqual(job["state"], "joining")

    def test_cut_between_scenes_is_not_odd(self):
        self.assertFalse(looks.odd_one_out(look(20), look(200), look(205)))
        self.assertTrue(looks.odd_one_out(look(20), look(200), look(22)))

    def test_laptop_with_a_faulty_card_is_kept_off(self):
        job = self.job(9)
        self.beat("bad"), self.beat("good")
        for n in (1, 4, 7):
            self.finish(job, n, "bad", 1, look(0))
            self.finish(job, n, "good", 1, look(80))
        self.assertIsNone(self.take("bad"))

    # ---- trouble

    def test_broken_laptop_is_kept_off_and_others_finish(self):
        job = self.job(5)
        self.beat("bad"), self.beat("good")
        for _ in range(jobs.GIVE_UP_LAPTOP):
            self.fail(job, "bad", "driver crashed")
        self.assertIsNone(self.take("bad"))
        for _ in range(5):
            self.finish(job, self.take("good"), "good", 1)
        self.assertEqual(job["state"], "joining")

    def test_only_laptop_fails_then_retry(self):
        job = self.job(5)
        self.beat("a")
        for _ in range(jobs.GIVE_UP_LAPTOP):
            self.fail(job, "a", "no camera")
        self.assertIn("Every connected laptop failed", self.farm.stuck(job))
        for _ in range(60):
            self.now += 3
            self.beat("a")
            self.farm.tick()
        self.assertEqual(self.alerts, ["film is stuck"])
        self.farm.retry(job)
        self.assertEqual(self.take("a"), 1)

    def test_frame_that_fails_everywhere_is_reported(self):
        job = self.job(1)
        for lid in "abc":
            self.beat(lid)
            self.fail(job, lid, "bad frame")
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.alerts, ["film: some frames failed"])

    def test_blender_versions_must_match(self):
        job = self.job()
        self.assertFalse(self.beat("old", blenders=["4.2"])["work"])
        self.assertIsNone(self.take("old"))
        self.assertIn("needs Blender 5.0", self.farm.stuck(job))
        self.assertEqual(self.farm.job_view(job, 0)["skipped"], {"old": "no Blender 5.0"})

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

    def test_list_of_the_first_version_still_opens(self):
        self.farm.folder.joinpath("state.json").write_text(json.dumps({"next_id": 2, "laptops": {
            "a": {"settings": {"mode": "always", "idle_minutes": 5, "battery": False, "cpu_only": False},
                  "frames": 1, "seconds": 2, "name": "a", "system": "x", "blenders": ["5.0"], "card": CPU}},
            "jobs": [{"id": 1, "name": "old", "blend": "old.blend", "size": 1, "sha": "0" * 64, "blender": "5.0",
                      "wishes": {}, "state": "queued", "created": 1, "warnings": [], "error": "", "problem": "",
                      "streak": {}, "info": {"start": 1, "end": 1}, "video": False,
                      "frames": {"1": {"state": "todo", "fails": 0, "bad": []}}}]}))
        self.farm = jobs.Farm(self.farm.folder)
        self.assertEqual(self.farm.laptops["a"]["settings"]["hot"], 87)
        self.farm.picture_of_everything()
        self.beat("a", card=CPU)
        self.assertEqual(self.take("a"), 1)

    # ---- over the internet

    def far_job(self, last=100, **more):
        job = self.job(last, **more)
        self.beat("far", far=True)
        self.assertEqual(self.farm.take("far")["frames"], [1])      # its pace is not known yet
        self.finish(job, 1, "far", 60)
        return job

    def test_far_laptop_works_ahead(self):
        job = self.far_job()
        self.assertEqual(self.farm.take("far")["frames"], list(range(2, 62)))       # an hour, alone
        self.farm.returned(job["id"], list(range(2, 62)), "far", None)
        self.beat("near")
        self.finish(job, self.take("near"), "near", 60)
        self.assertEqual(len(self.farm.take("far")["frames"]), 5)                   # five minutes, together
        self.assertEqual(len(self.farm.take("near")["frames"]), 1)

    def test_offline_for_a_while(self):
        """Frames rendered while offline are not given to anyone again."""
        job = self.far_job()
        self.farm.take("far")
        self.now += jobs.AWAY_FAR - 1
        self.farm.tick()
        self.assertIn("far", self.farm.live)
        self.now += 600
        self.farm.tick()
        self.assertEqual(self.farm.loans, {})
        self.beat("near")
        done = [{"job": job["id"], "round": 1, "frames": [n]} for n in range(2, 12)]
        self.beat("far", [job["id"], *range(12, 62)], far=True, sending=done)
        self.assertEqual(self.take("near"), 62)
        for _ in range(8):      # they stay reserved while they are being sent
            self.now += 3
            self.beat("near", [job["id"], 62])
            self.beat("far", [job["id"], *range(12, 62)], far=True, sending=done)
            self.farm.tick()
        self.assertIn((job["id"], 5, "far"), self.farm.loans)
        self.assertTrue(self.finish(job, 5, "far", 60))

    def test_work_ahead_is_handed_in_for_something_pressing(self):
        job = self.far_job()
        self.farm.take("far")
        task = [job["id"], *range(2, 62)]
        self.assertEqual(self.beat("far", task, far=True)["skip"], [])
        self.job(5, urgent=True)
        self.assertEqual(self.beat("far", task, far=True)["skip"], list(range(3, 62)))
        self.assertEqual({x[1] for x in self.farm.loans}, {2})
        job["state"] = "paused"
        news = self.beat("far", [job["id"], 2, 3], far=True)
        self.assertEqual((news["drop"], news["skip"]), (False, [3]))

    def test_idle_laptop_takes_over_from_the_end(self):
        job = self.far_job(20)
        self.farm.take("far")
        self.beat("near", speed=1.0)
        self.farm.laptops["far"]["speed"] = 1.0
        self.assertEqual(self.take("near"), 20)         # the one that would come last
        self.finish(job, 20, "near", 60)
        news = self.beat("far", [job["id"], *range(2, 21)], far=True)
        self.assertEqual((news["drop"], news["skip"]), (False, [20]))

    # ---- Unreal

    def test_unreal_frames_go_out_in_runs(self):
        job = self.farm.add("game", "Game.uproject", 1, "0" * 64, "5.0",
                            {"start": 0, "end": 499, "map": "/Game/M", "sequence": "/Game/S"}, kind="unreal")
        self.farm.checked(job, {"unreal": "5.4", "step": 1, "fps": 30, "fps_base": 1})
        self.beat("blender only"), self.beat("a", unreal=["5.4"]), self.beat("b", unreal=["5.4"])
        self.assertIsNone(self.farm.take("blender only"))
        self.assertEqual(self.farm.take("a")["frames"], list(range(0, 50)))
        self.assertEqual(self.farm.take("b")["frames"], list(range(50, 100)))
        for n in range(3):
            self.finish(job, n, "a", 60)
        self.farm.returned(job["id"], list(range(3, 50)), "a", None)
        self.assertEqual(self.farm.take("a")["frames"], list(range(3, 13)))     # ten minutes at 60 s each


class Laptop(unittest.TestCase):
    """When the laptop app may use the laptop."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.w = worker.Worker(Path(temp.name), None, "x", "x", {"5.0": ""}, CPU)
        self.now = {"idle_seconds": 0, "on_battery": False, "full_screen": False}
        for name in self.now:
            patch = mock.patch.object(idle, name, lambda name=name: self.now[name])
            patch.start()
            self.addCleanup(patch.stop)
        self.load = mock.Mock(busy=lambda: False)
        self.w.heat = {}

    def look(self, **now):
        self.now.update(now)
        self.w.usable, why = self.w.look(self.load)
        return self.w.usable

    def test_waits_then_gives_way(self):
        self.assertFalse(self.look(idle_seconds=299))
        self.assertTrue(self.look(idle_seconds=301))
        self.w.task = {"job": 1, "round": 1, "frames": [1]}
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

    def test_heat_pauses_and_carries_on(self):
        now = {"card": 70, "processor": None}
        clock = [100.0]
        with mock.patch.object(hardware, "temperatures", lambda: dict(now)), \
                mock.patch.object(worker.time, "monotonic", lambda: clock[0]):
            self.w.renderer = mock.Mock()

            def later(seconds, **heat):
                now.update(heat)
                clock[0] += seconds
                self.w.mind_the_heat()
                return self.w.cooling

            self.assertFalse(later(4))
            self.assertFalse(later(4, card=90))         # a short peak
            self.assertFalse(later(4, card=80))
            self.assertFalse(later(4, card=90))
            self.assertTrue(later(14))
            self.w.renderer.freeze.assert_called_once_with(True)
            self.assertTrue(later(4, card=80))          # not cool enough yet
            self.assertFalse(later(4, card=75))
            self.w.renderer.freeze.assert_called_with(False)
            self.assertFalse(later(20, card=60, processor=96))      # processors may be hotter
            later(4, processor=98)
            self.assertTrue(later(14))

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
        self.assertGreater(hardware.memory(), 500)
        heat = hardware.temperatures()
        print("\nthis computer:", hardware.memory(), "MB,", heat)
        self.assertTrue(all(t is None or 0 < t < 125 for t in heat.values()))
        idle.keep_awake(True)
        idle.keep_awake(False)


class Updating(unittest.TestCase):
    """New laptop apps come from the manager only."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in [*update.FILES, "run.py"]:
            (self.root / name).parent.mkdir(exist_ok=True)
            shutil.copy(common.ROOT / name, self.root / name)
        for name, value in {"ROOT": self.root, "STATE": self.root / "update/state.json",
                            "PREVIOUS": self.root / "update/previous"}.items():
            patch = mock.patch.object(update, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.secret = ed25519.new_secret()
        self.maker = ed25519.public(self.secret).hex()

    def package(self, number=1, secret=None, **changes):
        package = {"number": number, "files": {n: (common.ROOT / n).read_text("utf-8") for n in update.FILES}}
        package["files"].update(changes.pop("files", {}))
        package["sign"] = ed25519.sign(secret or self.secret, update._message("farm", package)).hex()
        return {**package, **changes}

    def test_published_signature_example(self):
        secret = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")     # RFC 8032
        signature = ed25519.sign(secret, b"\x72")
        self.assertTrue(signature.hex().startswith("92a009a9f0d4cab8720e820b5f642540a2b27b54"))
        self.assertTrue(ed25519.verify(ed25519.public(secret), b"\x72", signature))
        self.assertFalse(ed25519.verify(ed25519.public(secret), b"\x73", signature))

    def test_good_update(self):
        update.install(self.package(2, files={"farm/idle.py": "# new\n", "farm/extra.py": "x = 1\n"}), "farm", self.maker)
        self.assertEqual((self.root / "farm/idle.py").read_text(), "# new\n")
        self.assertTrue((self.root / "farm/extra.py").exists())
        self.assertIn("def idle_seconds", (self.root / "update/previous/farm/idle.py").read_text("utf-8"))
        with self.assertRaisesRegex(ValueError, "older"):
            update.install(self.package(1), "farm", self.maker)

    def test_bad_updates(self):
        before = update.fingerprint(self.root)
        tampered = self.package()
        tampered["files"]["farm/idle.py"] = "import evil"
        for package, farm in ((self.package(secret=ed25519.new_secret()), "farm"), (tampered, "farm"),
                              (self.package(number=1), "other farm"), ({**self.package(), "number": 9}, "farm"),
                              (self.package(files={"../x.py": ""}), "farm"), (self.package(files={"run.py": ""}), "farm"),
                              ({}, "farm")):
            with self.assertRaises((ValueError, KeyError)):
                update.install(package, farm, self.maker)
        with self.assertRaises(SyntaxError):
            update.install(self.package(files={"farm/idle.py": "def ("}), "farm", self.maker)
        self.assertEqual(update.fingerprint(self.root), before)

    def test_version_that_does_not_start_is_undone(self):
        update.install(self.package(3, files={"farm/worker.py": "raise RuntimeError('broken')\n"}), "farm", self.maker)
        # --help ends the good version right after it was started
        done = subprocess.run([sys.executable, str(self.root / "run.py"), "laptop", "--help"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Going back", done.stdout)
        self.assertEqual(update.refused(), [3])
        self.assertEqual(update.fingerprint(self.root), update.fingerprint(common.ROOT))


class Unreal(unittest.TestCase):
    """The Unreal part, against a small program that behaves like the editor."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.options = {"map": "/Game/M", "sequence": "/Game/S", "width": 64, "height": 32}

    def test_finding_unreal(self):
        editor = "Engine/Binaries/Win64/UnrealEditor-Cmd.exe" if common.WINDOWS else "Engine/Binaries/Linux/UnrealEditor"
        (self.root / editor).parent.mkdir(parents=True)
        (self.root / editor).touch()
        common.write_json(self.root / "Engine/Build/Build.version", {"MajorVersion": 5, "MinorVersion": 4})
        with mock.patch.dict(os.environ, FARM_UNREAL=str(self.root)):
            self.assertEqual(Path(unreal.find()["5.4"]), self.root / editor)

    @unittest.skipIf(common.WINDOWS, "the pretend editor is a shell script")
    def test_rendering_a_run(self):
        editor = self.root / "editor"
        editor.write_text(f"""#!{sys.executable}
import json, os, time
plan = json.load(open(os.environ["FARM_UNREAL_PLAN"]))
for n in range(plan["first"], plan["last"] + 1):
    if n == 7:
        json.dump({{"error": "lost the graphics card"}}, open(plan["report"], "w")); raise SystemExit
    open(plan["folder"] + "/frame_%06d.png" % n, "w").write("x"); time.sleep(0.1)
json.dump({{"error": ""}}, open(plan["report"], "w"))
""")
        editor.chmod(0o755)
        r = unreal.UnrealRenderer(str(editor), self.root / "G.uproject", self.options, self.root, lambda: False)
        self.assertEqual([frame for frame, _, _ in r.render([1, 2, 3, 4])], [1, 2, 3, 4])
        got = []
        with self.assertRaisesRegex(unreal.RenderFailed, "lost the graphics card"):
            for frame, _, _ in r.render([5, 6, 7, 8]):
                got.append(frame)
        self.assertEqual(got, [5, 6])

    def test_script_inside_unreal(self):
        """Runs our script against a stand-in for Unreal's own Python module."""
        plan = self.root / "plan.json"
        common.write_json(plan, {**self.options, "first": 10, "last": 19, "folder": "out",
                                 "report": str(self.root / "report.json")})
        fake = mock.MagicMock()
        out = mock.MagicMock()
        config = fake.get_editor_subsystem.return_value.get_queue.return_value.allocate_new_job.return_value \
            .get_configuration.return_value
        config.find_or_add_setting_by_class.side_effect = \
            lambda kind: out if kind is fake.MoviePipelineOutputSetting else mock.MagicMock()
        with mock.patch.dict(sys.modules, unreal=fake), mock.patch.dict(os.environ, FARM_UNREAL_PLAN=str(plan)):
            exec(compile(unreal.SCRIPT.read_text("utf-8"), "render_unreal.py", "exec"), {})
        self.assertEqual((out.custom_start_frame, out.custom_end_frame), (10, 20))
        fake.SoftObjectPath.assert_any_call("/Game/S.S")
        fake.EditorPythonScripting.set_keep_python_script_alive.assert_called_once_with(True)
        done = fake.MoviePipelinePIEExecutor.return_value.on_executor_finished_delegate.add_callable_unique.call_args[0][0]
        done(None, True)
        self.assertEqual(common.read_json(self.root / "report.json"), {"error": ""})
        fake.SystemLibrary.quit_editor.assert_called_once()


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
        self.assertEqual(self.client(self.boss.config["key"].lower()).call("GET", "/api/w/hello")["protocol"], common.PROTOCOL)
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
        self.boss.farm.checked(job, {"start": 1, "end": 1, "step": 1})
        picture = self.boss.folder / "x.png"
        part = b"IDAT" + b"colours"
        good = (b"\x89PNG\r\n\x1a\n" + (len(part) - 4).to_bytes(4, "big") + part + zlib.crc32(part).to_bytes(4, "big")
                + b"\0\0\0\0IEND" + zlib.crc32(b"IEND").to_bytes(4, "big"))
        path = f"/api/w/frame/{job['id']}/1?laptop=lap&round=1&seconds=1.0&memory=5&look="
        for bad in (good[:-6], good.replace(b"colours", b"colourz"), b"hello"):
            picture.write_bytes(bad)
            with self.assertRaises(client.Refused):
                self.client().call("POST", path, file=picture)
            self.assertEqual(job["frames"]["1"]["state"], "todo")
        picture.write_bytes(good)
        self.assertTrue(self.client().call("POST", path, file=picture)["used"])

    def test_who_may_connect(self):
        with mock.patch.object(network, "apps", lambda: [{"app": "Tailscale", "address": "100.101.1.1"}]):
            self.boss.ask_apps()
            for source, local, good in (
                    ("127.0.0.1", "127.0.0.1", True), ("192.168.1.7", "192.168.1.5", True),
                    ("100.90.2.2", "100.101.1.1", True),        # through Tailscale
                    ("100.90.2.2", "100.70.3.3", False),        # a phone network that uses the same range
                    ("8.8.8.8", "192.168.1.5", False), ("8.8.8.8", "100.101.1.1", False)):
                self.assertEqual(self.boss.allowed(source, local), good, source)
            invitation = self.boss.invitation()
            self.assertEqual(invitation["others"], [f"100.101.1.1:{self.port}"])

    def test_reading_the_private_address(self):
        for output, address in (("100.101.102.103\nfd7a:115c:a1e0::1\n", "100.101.102.103"),
                                ("100.119.62.6/16\n", "100.119.62.6"), ("", None),
                                ("NeedsLogin 1.90.4.8\n", None), ("8.8.8.8", None)):
            with mock.patch.object(network, "_run", lambda *a: output), \
                    mock.patch.object(network.shutil, "which", lambda x: x if x == "tailscale" else None), \
                    mock.patch.dict(os.environ):
                os.environ.pop("FARM_PRIVATE_ADDRESS", None)
                found = [x for x in network.apps() if x["app"] == "Tailscale"]
            self.assertEqual(found, [{"app": "Tailscale", "address": address}])

    def test_other_addresses_are_tried(self):
        c = client.Client("127.0.0.1:1", self.boss.config["key"], self.boss.config["farm"],
                          [f"127.0.0.1:{self.port}"])
        self.assertTrue(c.reach())
        self.assertEqual(c.port, self.port)

    def bad_line(self, cut):
        """A connection that breaks again and again: every `cut`-th answer or request is lost."""
        count, real = [0], client.http.client.HTTPConnection

        class Line(real):
            def request(self, *args, **more):
                count[0] += 1
                if count[0] % cut == 0:
                    raise OSError("the line dropped")
                super().request(*args, **more)

            def getresponse(self):
                answer = super().getresponse()
                if count[0] % cut == cut - 1:       # it arrived, but the answer did not
                    raise OSError("the line dropped")
                return answer

        return mock.patch.object(client.http.client, "HTTPConnection", Line), count

    def test_large_files_go_on_after_a_break(self):
        content = os.urandom(23 << 20)
        big = self.boss.folder / "big.bin"
        big.write_bytes(content)
        job = self.boss.farm.add("film", "film.blend", len(content), common.sha256(content), "5.0", {})
        self.boss.farm.dir(job).mkdir(parents=True)
        shutil.copy(big, self.boss.farm.dir(job) / "package")
        c, target = self.client(), self.boss.folder / "copy.bin"
        broken, count = self.bad_line(4)
        with broken, mock.patch.object(client.time, "sleep", lambda s: None), \
                mock.patch.object(client.time, "monotonic", iter(range(0, 10 ** 6, 40)).__next__):
            c.download("/api/w/project/1", target, len(content), job["sha"], lambda: True)
            self.assertEqual(target.read_bytes(), content)
            down = count[0]
            path = "/api/w/submit?name=x.blend&once=abc"
            for _ in range(2):      # nonsense content is refused, but only after every byte arrived
                with self.assertRaisesRegex(client.Refused, "not a Blender project"):
                    c.persist(lambda: c.upload(path, big))
        self.assertLess(down, 24)
        self.assertEqual(list((self.boss.folder / "incoming").iterdir()), [])

    def test_repeated_request_adds_one_job(self):
        cookie = self.cookie()
        name = "ab" * 16
        for at, part in ((0, b"BLEN"), (0, b"BLEN"), (4, b"DER-v500")):
            raw = self.web("POST", f"/api/piece/{name}?at={at}", part, cookie)[1]
        self.assertEqual(json.loads(raw)["have"], 12)
        ask = f"/api/jobs?name=x.blend&upload={name}&once={name}"
        first, second = (self.web("POST", ask, b"", cookie)[1] for _ in range(2))
        self.assertEqual((first, len(self.boss.farm.jobs)), (second, 1))
        self.assertEqual((self.boss.farm.dir(self.boss.farm.jobs[1]) / "package").read_bytes(), b"BLENDER-v500")
        self.assertEqual(self.web("POST", f"/api/piece/{name}?at=0", b"x")[0].status, 403)
        self.assertEqual(self.web("POST", "/api/piece/..%2Fconfig.json?at=0", b"x", cookie)[0].status, 404)

    def test_outbox_survives_a_restart(self):
        job = self.boss.farm.add("film", "film.blend", 1, "0" * 64, "5.0", {})
        self.boss.farm.checked(job, {"start": 1, "end": 3, "step": 1})
        part = b"IDATx"
        good = (b"\x89PNG\r\n\x1a\n\0\0\0\x01" + part + zlib.crc32(part).to_bytes(4, "big")
                + b"\0\0\0\0IEND" + zlib.crc32(b"IEND").to_bytes(4, "big"))
        report = {"seconds": 1.0, "memory": 0, "look": None}
        lost = client.Client("127.0.0.1:1", self.boss.config["key"])
        box = outbox.Outbox(self.boss.folder / "box", lost, "lap")
        for n in (1, 2, 3):
            picture = self.boss.folder / "frame.png"
            picture.write_bytes(good if n != 2 else b"broken")
            box.put(1, 1, n, picture, report)
        again = outbox.Outbox(self.boss.folder / "box", self.client(), "lap")
        self.assertEqual([x["frames"] for x in again.waiting()], [[1], [2], [3]])
        stop = threading.Event()
        threading.Thread(target=again.loop, args=(stop, lambda: True), daemon=True).start()
        for _ in range(60):
            if not again.items:
                break
            time.sleep(0.1)
        stop.set()
        self.assertEqual([f["state"] for f in job["frames"].values()], ["done", "todo", "done"])
        self.assertEqual(list((self.boss.folder / "box").iterdir()), [])

    def test_unreal_uploads_are_checked(self):
        cookie = self.cookie()
        pack = io.BytesIO()
        with zipfile.ZipFile(pack, "w") as z:
            z.writestr("Game/Game.uproject", json.dumps({"EngineAssociation": "5.4"}))
        ask = "/api/jobs?name=Game.zip&kind=unreal&start=0&end=9"
        self.assertIn(b"map", self.web("POST", ask, pack.getvalue(), cookie)[1])
        ask += "&map=/Game/Maps/City&sequence=/Game/Films/Shot"
        self.assertEqual(self.web("POST", ask + "%22;quit", pack.getvalue(), cookie)[0].status, 400)
        self.assertEqual(self.web("POST", ask, pack.getvalue(), cookie)[0].status, 200)
        job = self.boss.farm.jobs[1]
        self.boss.check(job)
        self.assertEqual((job["state"], len(job["frames"]), job["info"]["unreal"]), ("queued", 10, "5.4"))

    def test_sound_can_be_added_changed_and_removed(self):
        cookie = self.cookie()
        job = self.boss.farm.add("film", "film.blend", 1, "0" * 64, "5.0", {})
        self.boss.farm.dir(job).mkdir(parents=True)
        self.assertIn(b"sound file", self.web("POST", "/api/jobs/1/sound?name=x.exe", b"x", cookie)[1])
        self.web("POST", "/api/jobs/1/sound?name=voice.mp3", b"one", cookie)
        self.web("POST", "/api/jobs/1/sound?name=better.wav", b"two", cookie)
        self.assertEqual((job["sound"], self.boss.added_sound(job).read_bytes()), ("better.wav", b"two"))
        self.web("POST", "/api/jobs/1/silent", b"{}", cookie)
        self.assertEqual((job["sound"], self.boss.added_sound(job)), (None, None))

    def test_phone_alerts(self):
        """Against a stand-in for ntfy: what is sent, when, and how often."""
        heard = []

        class Ntfy(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                heard.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        ntfy = http.server.HTTPServer(("127.0.0.1", 0), Ntfy)
        threading.Thread(target=ntfy.serve_forever, daemon=True).start()
        self.addCleanup(ntfy.server_close)
        self.addCleanup(ntfy.shutdown)
        alerts, cookie = self.boss.alerts, self.cookie()
        alerts.settings["server"] = f"http://127.0.0.1:{ntfy.server_address[1]}"
        alerts.send("finished", "job 1", "film is finished", "")
        view = json.loads(self.web("POST", "/api/alerts/settings", b'{"on": true}', cookie)[1])
        self.assertRegex(view["topic"], r"^renderfarm-[0-9a-f]{20}$")
        self.web("POST", "/api/alerts/test", b"{}", cookie)
        for _ in range(3):
            alerts.send("problem", "gone a", "a dropped out", "Its frame goes to another laptop.")
        alerts.send("finished", "job 1", "film is finished", "\u092b\u093f\u0932\u094d\u092e")
        self.web("POST", "/api/alerts/settings", b'{"problem": false}', cookie)
        alerts.send("problem", "gone b", "b dropped out", "")
        for _ in range(50):
            if len(heard) >= 3:
                break
            time.sleep(0.1)
        time.sleep(0.2)
        self.assertEqual([x["title"] for x in heard], ["Render farm", "a dropped out", "film is finished"])
        self.assertEqual({x["topic"] for x in heard}, {view["topic"]})
        self.assertEqual(common.read_json(self.boss.folder / "config.json")["alerts"]["problem"], False)

    def test_addon_download(self):
        _, raw = self.web("GET", "/api/blender-addon.zip", headers=self.cookie())
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            self.assertEqual({x.split("/")[0] for x in z.namelist()}, {addon.FOLDER})
            self.assertEqual(json.loads(z.read(f"{addon.FOLDER}/join.json"))["key"], self.boss.config["key"])
        self.assertEqual(self.web("GET", "/api/blender-addon.zip")[0].status, 401)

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
