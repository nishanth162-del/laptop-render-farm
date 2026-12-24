"""Runs inside Blender on the manager: joins the finished pictures into an MP4.
Blender does this itself, so no separate video program is needed."""
import json
import os
import sys

import bpy

plan = json.loads(open(sys.argv[sys.argv.index("--") + 1], encoding="utf-8").read())
folder, names, out = plan["folder"], plan["names"], plan["out"]

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
r = scene.render

picture = bpy.data.images.load(os.path.join(folder, names[0]))
width, height = picture.size
r.resolution_x, r.resolution_y = width // 2 * 2, height // 2 * 2    # MP4 needs even sizes
r.resolution_percentage = 100
r.fps, r.fps_base = plan["fps"], plan["fps_base"]
scene.frame_start, scene.frame_end = 1, len(names)

# The pictures already have their final colours, so change nothing.
scene.display_settings.display_device = "sRGB"
scene.view_settings.view_transform = "Standard"
scene.view_settings.look = "None"
scene.sequencer_colorspace_settings.name = "sRGB"

editor = scene.sequence_editor_create()
strips = editor.strips if hasattr(editor, "strips") else editor.sequences   # Blender 4.4+ / older
strip = strips.new_image("frames", os.path.join(folder, names[0]), 1, 1, fit_method="ORIGINAL")
for name in names[1:]:
    strip.elements.append(name)
if hasattr(strip, "frame_final_duration"):
    strip.frame_final_duration = len(names)

image = r.image_settings
if hasattr(image, "media_type"):        # Blender 5
    image.media_type = "VIDEO"
image.file_format = "FFMPEG"
r.ffmpeg.format = "MPEG4"
r.ffmpeg.codec = "H264"
r.ffmpeg.constant_rate_factor = "HIGH"
r.ffmpeg.ffmpeg_preset = "GOOD"
r.ffmpeg.audio_codec = "NONE"
r.use_sequencer = True
r.use_file_extension = False
r.filepath = out
bpy.ops.render.render(animation=True)
