"""Runs inside Blender on a laptop. Opens the project once, then renders one frame
each time the laptop app asks for one, so nothing is reloaded between frames.

It talks to the laptop app over a connection inside the same computer."""
import json
import os
import queue
import re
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


memory = [0]


def stats(*args):
    """Blender 5 reports the memory of the render here."""
    for number, unit in re.findall(r"Mem: ([\d.]+)\s?([KMG])", str(args[0]) if args else ""):
        memory[0] = max(memory[0], float(number) * {"K": 1 / 1024, "M": 1, "G": 1024}[unit])


def look(path):
    """A tiny summary of the picture: brightest value, then the brightness of 8 by 5 areas."""
    try:
        import numpy as np
        picture = bpy.data.images.load(path, check_existing=False)
        try:
            width, height = picture.size
            data = np.empty(width * height * 4, np.float32)
            picture.pixels.foreach_get(data)
        finally:
            bpy.data.images.remove(picture)
        data = data.reshape(height, width, 4)[::-1]
        # See-through parts count as grey, so an empty background is not taken for black.
        light = data[..., :3].mean(axis=2) * data[..., 3] + 0.5 * (1 - data[..., 3])
        rows, columns = (np.linspace(0, n, k + 1).astype(int) for n, k in ((height, 5), (width, 8)))
        areas = [light[rows[r]:max(rows[r + 1], rows[r] + 1), columns[c]:max(columns[c + 1], columns[c] + 1)].mean()
                 for r in range(5) for c in range(8)]
        return "".join(f"{min(255, max(0, round(float(x) * 255))):02x}" for x in [light.max(), *areas])
    except Exception as problem:
        print("No summary of this picture:", problem)
        return None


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
    if bpy.context.scene.render.engine == "CYCLES":
        bpy.app.handlers.render_stats.append(stats)
    send(ready=True, kind=kind, names=names)
except Exception as problem:
    send(error=f"Could not open the project: {str(problem).strip()}")
    os._exit(2)

while True:
    order = orders.get()
    began = time.time()
    try:
        memory[0] = 0
        render(order["frame"], order["out"])
        send(done=order["frame"], seconds=time.time() - began, look=look(order["out"]), memory=memory[0])
    except Exception as problem:
        send(failed=order["frame"], error=str(problem).strip())
