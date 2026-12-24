"""Runs inside Blender: installs the add-on and presses "Quick preview first"."""
import sys
import time

import bpy

bpy.ops.preferences.addon_install(filepath=sys.argv[sys.argv.index("--") + 1])
bpy.ops.preferences.addon_enable(module="laptop_render_farm")
import laptop_render_farm as farm  # noqa: E402

before = bpy.data.filepath
bpy.context.window_manager.farm.urgent = True
print(bpy.ops.farm.send(preview=True))
until = time.time() + 90
while farm.follow() is not None and time.time() < until:       # Blender's own clock does this when it has a window
    time.sleep(0.5)
print("SENT", farm.sending["text"])
assert bpy.data.filepath == before and not any(i.packed_file for i in bpy.data.images), "your own file changed"
