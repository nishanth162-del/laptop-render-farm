"""Sends the open scene to the laptop render farm, from inside Blender."""
import json
import os
import subprocess
import tempfile

import bpy

bl_info = {
    "name": "Laptop Render Farm",
    "description": "Send the open scene to your own render farm",
    "author": "Laptop Render Farm",
    "version": (1, 0, 0),
    "blender": (3, 1, 0),
    "location": "Properties > Render > Render farm",
    "category": "Render",
}

HERE = os.path.dirname(os.path.abspath(__file__))
sending = {}        # what is being sent now: process, folder and the last news


def news():
    try:
        with open(os.path.join(sending["folder"], "news.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, KeyError):
        return {}


def redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "PROPERTIES":
                area.tag_redraw()


def follow():
    """Called every half second while something is being sent."""
    ended = sending["process"].poll() is not None
    sending["text"] = news().get("text", "Getting ready")
    if ended:
        sending["process"] = None
        if not news().get("done"):
            sending["error"] = True
            if not news().get("error"):
                sending["text"] = "Something went wrong while sending."
    redraw()
    return None if ended else 0.5


class FARM_OT_send(bpy.types.Operator):
    """Pack a copy of this scene, textures included, and send it to the render farm. Your own file stays as it is"""
    bl_idname = "farm.send"
    bl_label = "Send to the farm"

    preview: bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return not sending.get("process")

    def execute(self, context):
        settings = context.window_manager.farm
        folder = tempfile.mkdtemp(prefix="render-farm-")
        name = os.path.basename(bpy.data.filepath) or "untitled.blend"
        copy = os.path.join(folder, "scene.blend")
        # A copy, so that packing does not change the file you are working on.
        bpy.ops.wm.save_as_mainfile(filepath=copy, copy=True)
        plan = os.path.join(folder, "plan.json")
        with open(plan, "w", encoding="utf-8") as f:
            json.dump({"copy": copy, "name": name, "preview": self.preview, "urgent": settings.urgent,
                       "blender": "%d.%d" % bpy.app.version[:2]}, f)
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        sending.clear()
        sending.update(folder=folder, text="Getting ready", error=False, process=subprocess.Popen(
            [bpy.app.binary_path, "--background", "--factory-startup", "--disable-autoexec",
             "--python", os.path.join(HERE, "send.py"), "--", plan],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options))
        bpy.app.timers.register(follow, first_interval=0.5)
        return {"FINISHED"}


class FARM_PT_panel(bpy.types.Panel):
    bl_label = "Render farm"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "render"

    def draw(self, context):
        layout = self.layout
        layout.operator("farm.send", text="Send to the farm", icon="RENDER_ANIMATION").preview = False
        layout.operator("farm.send", text="Quick preview first", icon="HIDE_OFF").preview = True
        layout.prop(context.window_manager.farm, "urgent")
        if sending.get("text"):
            layout.label(text=sending["text"], icon="ERROR" if sending.get("error") else "INFO")


class FarmSettings(bpy.types.PropertyGroup):
    urgent: bpy.props.BoolProperty(name="Urgent", description="Render this before the other jobs")


CLASSES = (FarmSettings, FARM_OT_send, FARM_PT_panel)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.WindowManager.farm = bpy.props.PointerProperty(type=FarmSettings)


def unregister():
    del bpy.types.WindowManager.farm
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
