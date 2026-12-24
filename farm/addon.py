"""Packs the Blender add-on, with this farm's join code inside."""
import io
import json
import time
import zipfile

from .common import ROOT

FOLDER = "laptop_render_farm"
FILES = {"__init__.py": "blender_addon/__init__.py", "send.py": "blender_addon/send.py",
         "farm/__init__.py": "farm/__init__.py", "farm/common.py": "farm/common.py",
         "farm/client.py": "farm/client.py"}


def pack(invitation):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, source in FILES.items():
            item = zipfile.ZipInfo(f"{FOLDER}/{name}", time.localtime()[:6])
            item.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(item, (ROOT / source).read_bytes())
        z.writestr(f"{FOLDER}/join.json", json.dumps(invitation))
    return out.getvalue()
