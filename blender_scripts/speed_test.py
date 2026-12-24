"""Runs inside Blender on a laptop, once: how fast does it render?

Renders the same small scene everywhere for a few seconds. The result, in million
samples per second, only means something next to that of another laptop."""
import json
import os
import sys
import time

import bpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devices  # noqa: E402

out, use_gpu = sys.argv[sys.argv.index("--") + 1:]
bpy.ops.wm.read_factory_settings(use_empty=False)
kind, names = devices.choose(use_gpu == "1")
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU" if kind == "CPU" else "GPU"
scene.cycles.use_denoising = False
scene.cycles.use_adaptive_sampling = False
scene.render.resolution_x, scene.render.resolution_y = 960, 540
scene.render.resolution_percentage = 100

# Monkeys on a floor: curved, shiny and see-through, like a real scene.
bpy.data.objects.remove(bpy.data.objects["Cube"])
bpy.ops.mesh.primitive_plane_add(size=30, location=(0, 0, -1))
for i in range(9):
    bpy.ops.mesh.primitive_monkey_add(size=1.6, location=(i % 3 * 2.2 - 2.2, i // 3 * 2.2 - 2.2, 0))
    ob = bpy.context.object
    ob.modifiers.new("Smooth", "SUBSURF").render_levels = 3
    material = bpy.data.materials.new("m")
    material.use_nodes = True
    shader = next(n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    shader.inputs["Roughness"].default_value = 0.1 + i * 0.08
    shader.inputs["Metallic"].default_value = float(i % 3 == 0)
    glass = shader.inputs.get("Transmission Weight") or shader.inputs.get("Transmission")
    glass.default_value = float(i % 3 == 1)
    ob.data.materials.append(material)


def seconds(samples):
    scene.cycles.samples = samples
    began = time.time()
    bpy.ops.render.render()
    return time.time() - began


seconds(1)                      # loads everything, so the next ones measure rendering alone
base = seconds(1)
samples, took = 4, seconds(4)
while took - base < 3 and samples < 20000:      # long enough to be reliable
    samples *= min(16, max(2, round(4 / max(took - base, 0.05))))
    took = seconds(samples)
speed = 960 * 540 * (samples - 1) / max(took - base, 0.01) / 1e6
with open(out, "w", encoding="utf-8") as f:
    json.dump({"speed": round(speed, 3), "kind": kind}, f)
