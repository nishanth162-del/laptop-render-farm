"""Runs inside Blender: saves a small moving scene to render in the tests."""
import sys

import bpy

out, samples, script = sys.argv[sys.argv.index("--") + 1:]
bpy.ops.wm.read_factory_settings(use_empty=False)
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = int(samples)
scene.cycles.use_adaptive_sampling = False
scene.cycles.use_denoising = False
scene.render.resolution_x, scene.render.resolution_y = 320, 180
scene.render.resolution_percentage = 100
scene.render.fps = 24
scene.frame_start, scene.frame_end = 1, 24
cube = bpy.data.objects["Cube"]
cube.location.x = -3
cube.keyframe_insert("location", frame=1)
cube.location.x = 3
cube.keyframe_insert("location", frame=24)
text = bpy.data.texts.new("startup.py")     # must not run unless it was allowed
text.write(f"open({script!r}, 'w').write('ran')")
text.use_module = True
bpy.ops.wm.save_as_mainfile(filepath=out)
