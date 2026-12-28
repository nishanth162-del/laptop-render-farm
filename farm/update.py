"""Keeps the laptop app the same as the manager's, without anyone visiting each laptop.

The manager signs its copy with a private key that only it has. A laptop checks that
signature against the public key it got when it joined, and refuses anything older."""
import re
import shutil
from pathlib import Path

from . import ed25519
from .common import ROOT, log, read_json, remove_tree, replace, sha256, write_json

# The start files and run.py stay as they are: they are what brings the old version
# back if a new one does not work.
FILES = ["farm/__init__.py", "farm/client.py", "farm/common.py", "farm/ed25519.py", "farm/hardware.py",
         "farm/idle.py", "farm/outbox.py", "farm/renderer.py", "farm/unreal.py", "farm/update.py", "farm/worker.py",
         "blender_scripts/devices.py", "blender_scripts/render_frames.py",
         "blender_scripts/render_unreal.py", "blender_scripts/speed_test.py"]
STATE = ROOT / "update" / "state.json"
PREVIOUS = ROOT / "update" / "previous"


def fingerprint(root=ROOT):
    return sha256("\n".join(f"{name} {sha256((Path(root) / name).read_bytes())}" for name in FILES).encode())


def _message(farm, package):
    files = "\n".join(f"{name} {sha256(text.encode())}" for name, text in sorted(package["files"].items()))
    return f"laptop app\n{farm}\n{package['number']}\n{files}".encode()


def pack(secret, farm, number):
    """On the manager: its own copy, signed."""
    package = {"number": number, "files": {name: (ROOT / name).read_bytes().decode("utf-8") for name in FILES}}
    package["sign"] = ed25519.sign(secret, _message(farm, package)).hex()
    return package


def possible():
    """Not in the manager's own folder: there the files are already the newest."""
    return not (ROOT / "farm" / "manager.py").exists()


def refused():
    return (read_json(STATE) or {}).get("refused", [])


def install(package, farm, maker):
    """On a laptop: check the package and put it in place. Raises ValueError if it is not right."""
    state = read_json(STATE) or {}
    try:
        good = ed25519.verify(bytes.fromhex(maker), _message(farm, package), bytes.fromhex(package["sign"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        good = False
    if not good:
        raise ValueError("It was not signed by this farm's manager.")
    if package["number"] <= state.get("number", 0):
        raise ValueError("It is older than the one here.")
    if not all(re.fullmatch(r"(farm|blender_scripts)/\w+\.py", name) for name in package["files"]):
        raise ValueError("It holds files that do not belong in it.")
    for name, text in package["files"].items():
        compile(text, name, "exec")     # a damaged file is noticed before anything is replaced

    remove_tree(PREVIOUS)
    for name in FILES:
        if (ROOT / name).exists():
            (PREVIOUS / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, PREVIOUS / name)
    write_json(STATE, {**state, "number": package["number"], "trial": True, "starts": 0})
    for name, text in package["files"].items():
        place = ROOT / name
        place.parent.mkdir(parents=True, exist_ok=True)
        temp = place.with_suffix(".new")
        temp.write_bytes(text.encode("utf-8"))
        replace(temp, place)
    log("The laptop app was updated by the manager.")


def works():
    """The new version reached the manager, so keep it."""
    state = read_json(STATE)
    if state and state.get("trial"):
        write_json(STATE, {**state, "trial": False})
        remove_tree(PREVIOUS)


