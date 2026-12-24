"""Chooses what Cycles renders with. Also run on its own to report the graphics card."""
import json
import sys

import bpy


def choose(use_gpu=True):
    """Turn on the best graphics card Blender supports. Returns (kind, names)."""
    import addon_utils
    if "cycles" not in bpy.context.preferences.addons:
        addon_utils.enable("cycles")
    addon = bpy.context.preferences.addons.get("cycles")
    if addon is None:
        return "CPU", []
    prefs = addon.preferences
    if use_gpu:
        for kind in ("OPTIX", "CUDA", "HIP", "METAL", "ONEAPI"):
            try:
                prefs.compute_device_type = kind
            except TypeError:       # this Blender was built without that kind
                continue
            try:
                getattr(prefs, "refresh_devices", prefs.get_devices)()
            except Exception:
                continue
            cards = [d for d in prefs.devices if d.type == kind]
            if cards:
                for d in prefs.devices:
                    d.use = d.type == kind
                return kind, [d.name for d in cards]
    prefs.compute_device_type = "NONE"
    return "CPU", []


if __name__ == "__main__":
    kind, names = choose()
    with open(sys.argv[sys.argv.index("--") + 1], "w", encoding="utf-8") as f:
        json.dump({"kind": kind, "names": names}, f)
