"""Runs inside Blender on a laptop. Opens the project once, then renders one frame
each time the laptop app asks for one, so nothing is reloaded between frames.

It talks to the laptop app over a connection inside the same computer."""
import json
import os
import queue
import socket
import sys
import threading
import time

import bpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devices  # noqa: E402

port, token, blend, options = sys.argv[sys.argv.index("--") + 1:]
options = json.loads(options)
link = socket.create_connection(("127.0.0.1", int(port)))
orders = queue.Queue()


def send(**message):
    link.sendall((json.dumps(message) + "\n").encode())


def listen():
    for line in link.makefile("r", encoding="utf-8"):
        orders.put(json.loads(line))
    os._exit(3)     # the laptop app is gone, so stop using the computer


def prepare():
    scene = bpy.context.scene
    r = scene.render
    kind, names = "GPU", []
    if r.engine == "CYCLES":
        kind, names = devices.choose(options.get("gpu", True))
        scene.cycles.device = "CPU" if kind == "CPU" else "GPU"
        # Every laptop must clean up noise the same way, or the video flickers.
        if getattr(scene.cycles, "denoiser", "") == "OPTIX":
            scene.cycles.denoiser = "OPENIMAGEDENOISE"
    if options.get("percent"):
        r.resolution_percentage = options["percent"]
    if options.get("samples"):
        if r.engine == "CYCLES":
            scene.cycles.samples = options["samples"]
        elif hasattr(scene, "eevee"):
            scene.eevee.taa_render_samples = options["samples"]
    image = r.image_settings
    was_png = image.file_format == "PNG"
    if hasattr(image, "media_type"):        # Blender 5
        image.media_type = "IMAGE"
    image.file_format = "PNG"
    image.color_mode = "RGBA" if r.film_transparent else "RGB"
    if not was_png:
        image.color_depth = "8"
    r.use_multiview = False
    r.use_file_extension = True
    r.use_overwrite = True
    r.use_placeholder = False
    return kind, names


def render(frame, out):
    scene = bpy.context.scene
    if os.path.exists(out):
        os.remove(out)
    scene.frame_set(frame)
    scene.render.filepath = out
    bpy.ops.render.render(write_still=True)
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise RuntimeError("Blender finished but wrote no picture.")


send(token=token)
threading.Thread(target=listen, daemon=True).start()
try:
    bpy.ops.wm.open_mainfile(filepath=blend, load_ui=False,
                             use_scripts=bool(options.get("allow_scripts")))
    kind, names = prepare()
    send(ready=True, kind=kind, names=names)
except Exception as problem:
    send(error=f"Could not open the project: {str(problem).strip()}")
    os._exit(2)

while True:
    order = orders.get()
    began = time.time()
    try:
        render(order["frame"], order["out"])
        send(done=order["frame"], seconds=time.time() - began)
    except Exception as problem:
        send(failed=order["frame"], error=str(problem).strip())
