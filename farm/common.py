"""Pieces shared by the manager and the laptop app.

Only the Python standard library is used, so everything runs on the Python that
ships inside Blender and nothing else has to be installed.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROTOCOL = 2            # raise this when manager and laptop app stop being compatible
DEFAULT_PORT = 8470     # TCP for the web page and laptops, UDP for finding the manager
WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"
ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "blender_scripts"

_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no I, O, 0 or 1: easy to misread


def log(text):
    print(time.strftime("%H:%M:%S ") + text, flush=True)


def make_code(length):
    code = "".join(secrets.choice(_LETTERS) for _ in range(length))
    return "-".join(code[i:i + 4] for i in range(0, length, 4))


def clean_code(text):
    return re.sub(r"[^A-Z0-9]", "", str(text).upper())


# ---------------------------------------------------------------- signatures
# The join code itself never travels over the network. Each side proves that it
# knows the code by signing what it sends, which also shows if it was changed.

def sign(key, *parts):
    message = "\n".join(str(p) for p in parts).encode()
    return hmac.new(clean_code(key).encode(), message, hashlib.sha256).hexdigest()


def signature_ok(given, key, *parts):
    return hmac.compare_digest(str(given or "").encode(), sign(key, *parts).encode())


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------- files

def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path, data):
    """Write in one step, so a power cut never leaves half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    replace(temp, path)


def replace(source, target):
    """os.replace, retried: on Windows a virus scanner can hold a new file briefly."""
    for attempt in range(20):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.1)


def remove_tree(path):
    shutil.rmtree(path, ignore_errors=True)


def is_zip(path):
    """Looks at the start too: a .blend can hold bytes near its end that look like a zip."""
    import zipfile
    with open(path, "rb") as f:
        return f.read(2) == b"PK" and zipfile.is_zipfile(path)


def unpack_project(package, blend, target):
    """Put an uploaded .blend, or a .zip holding one, into the folder `target`."""
    import zipfile
    target = Path(target)
    remove_tree(target)
    target.mkdir(parents=True)
    if not is_zip(package):
        shutil.copyfile(package, target / blend)
        return
    base = target.resolve()
    with zipfile.ZipFile(package) as z:
        for item in z.infolist():
            place = (target / item.filename.replace("\\", "/")).resolve()
            if place != base and base not in place.parents:
                raise ValueError("The zip holds a file that points outside its folder.")
        z.extractall(target)


# ------------------------------------------------------------------- network

def lan_ip():
    """This computer's address on the home network (nothing is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


# ------------------------------------------------------------------- Blender

def _blender_places():
    for item in os.environ.get("FARM_BLENDER", "").split(os.pathsep):
        if item:
            yield Path(item)
    exe = Path(sys.executable).resolve()
    name = "blender.exe" if WINDOWS else "blender"
    # Running on Blender's own Python: <blender>/<version>/python/bin/python
    if len(exe.parents) > 4:
        yield exe.parents[3] / name
        yield exe.parents[4] / "MacOS" / "Blender"
    if WINDOWS:
        for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            base = os.environ.get(var)
            if base:
                yield from Path(base).glob("Blender Foundation/*/blender.exe")
                yield Path(base) / "Steam/steamapps/common/Blender/blender.exe"
    elif MAC:
        yield from Path("/Applications").glob("Blender*.app/Contents/MacOS/Blender")
    else:
        yield from Path("/opt").glob("blender*/blender")
        yield Path("/snap/bin/blender")
    found = shutil.which("blender")
    if found:
        yield Path(found)


def quiet_process():
    """Popen options: no extra window, and lower priority than the owner's programs."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW
                | subprocess.BELOW_NORMAL_PRIORITY_CLASS}
    return {}


def polite(command):
    command = [str(c) for c in command]
    return command if WINDOWS or not shutil.which("nice") else ["nice", "-n", "10"] + command


def find_blenders():
    """{'5.0': 'C:/.../blender.exe', ...} for every Blender on this computer."""
    found, seen = {}, set()
    for path in _blender_places():
        try:
            key = str(path.resolve())
            if key in seen or not path.is_file():
                continue
            seen.add(key)
            out = subprocess.run([str(path), "--version"], capture_output=True, text=True,
                                 timeout=120, errors="replace", **quiet_process()).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(r"Blender (\d+\.\d+)", out)
        if match:
            found.setdefault(match.group(1), str(path))
    return found


def newest(versions):
    return max(versions, key=lambda v: [int(x) for x in v.split(".")])


def blender_command(blender, script, *args):
    return polite([blender, "--background", "--disable-autoexec",
                   "--python", SCRIPTS / script, "--", *args])
