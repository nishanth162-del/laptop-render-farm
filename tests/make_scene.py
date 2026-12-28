"""Runs inside Blender: saves a small moving scene to render in the tests."""
import os
import sys
import wave

import bpy

out, samples, script, special = sys.argv[sys.argv.index("--") + 1:]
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
folder = os.path.dirname(out)
if special in ("sound", "heavy"):
    with wave.open(os.path.join(folder, "music.wav"), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
        # The heavy one makes a file that takes a while to copy.
        w.writeframes(bytes(range(256)) * 32 if special == "sound" else os.urandom(18_000_000))
    editor = scene.sequence_editor_create()
    strips = editor.strips if hasattr(editor, "strips") else editor.sequences
    strips.new_sound("music", os.path.join(folder, "music.wav"), 1, 1)
    bpy.ops.file.pack_all()
if special == "fade":
    scene.view_settings.exposure = -30
    scene.keyframe_insert("view_settings.exposure", frame=4)
    scene.view_settings.exposure = 0
    scene.keyframe_insert("view_settings.exposure", frame=12)
if special == "texture":        # a picture next to the .blend, not inside it
    picture = bpy.data.images.new("stripes", 8, 8)
    picture.filepath_raw, picture.file_format = os.path.join(folder, "stripes.png"), "PNG"
    picture.save()
    bpy.data.images.remove(picture)
    material = cube.data.materials[0]
    material.use_nodes = True
    node = material.node_tree.nodes.new("ShaderNodeTexImage")
    node.image = bpy.data.images.load(os.path.join(folder, "stripes.png"))
bpy.ops.wm.save_as_mainfile(filepath=out)
