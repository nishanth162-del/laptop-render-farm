"""Runs in a second, hidden Blender, so that the one you work in never has to wait:
packs everything into the copy of the scene and sends it to the manager."""
import json
import os
import secrets
import sys
import time
from urllib.parse import urlencode

import bpy

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from farm.client import CalledOff, Client, Refused, Unreachable  # noqa: E402
from farm.common import read_json, write_json  # noqa: E402

plan = read_json(sys.argv[sys.argv.index("--") + 1])
folder = os.path.dirname(plan["copy"])


def tell(text, **more):
    write_json(os.path.join(folder, "news.json"), {"text": text, **more})


try:
    join = read_json(os.path.join(HERE, "join.json"))
    client = Client(join["manager"], join["key"], join["farm"], join.get("others", ()))
    tell("Looking for the farm")
    if not client.reach():
        raise Unreachable()
    tell("Packing textures")
    bpy.ops.wm.open_mainfile(filepath=plan["copy"], load_ui=False, use_scripts=False)
    for pack in (bpy.ops.file.pack_all, bpy.ops.file.pack_libraries):
        try:
            pack()
        except RuntimeError as problem:     # a missing file: the farm's own check will name it
            print(problem)
    bpy.ops.wm.save_as_mainfile(filepath=plan["copy"], compress=True)
    tell("Sending")
    began, once = time.monotonic(), secrets.token_hex(16)
    client.persist(lambda: client.upload(       # goes on by itself after a dropped connection
        "/api/w/submit?" + urlencode({
            "name": plan["name"], "blender": plan["blender"], "preview": int(plan["preview"]),
            "urgent": int(plan["urgent"]), "once": once}), plan["copy"], lambda part: tell(f"Sending, {part:.0%}")),
        lambda: time.monotonic() - began < 6 * 3600)
    tell("Sent. Follow it on the farm's web page.", done=True)
except (Unreachable, CalledOff):
    tell("The manager does not answer. Is it switched on?", error=True)
except Refused as problem:
    tell(str(problem), error=True)
except Exception as problem:
    tell(f"Could not send: {problem}", error=True)
finally:
    for name in os.listdir(folder):
        if name.startswith("scene.blend"):
            os.remove(os.path.join(folder, name))
