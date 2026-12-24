"""Starts the farm: `python run.py manager` or `python run.py laptop`."""
import json
import os
import shutil
import subprocess
import sys
import traceback

RESTART = 42        # the laptop app updated itself and wants to start again
HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "update", "state.json")
PREVIOUS = os.path.join(HERE, "update", "previous")


def update_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(state):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def go_back(state):
    """The new version does not work here. Put the one before it back."""
    print("The updated laptop app did not start. Going back to the one before it.", flush=True)
    if os.path.isdir(PREVIOUS):
        shutil.copytree(PREVIOUS, HERE, dirs_exist_ok=True)
        shutil.rmtree(PREVIOUS, ignore_errors=True)
    save({**state, "trial": False, "refused": [state.get("number", 0)]})


def again():
    if os.name == "nt":
        if os.environ.get("FARM_LOOP"):     # Start-Laptop.bat starts it again
            sys.exit(RESTART)
        sys.exit(subprocess.call([sys.executable, *sys.orig_argv[1:]]))
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


def main():
    if sys.version_info < (3, 10):
        sys.exit("Python 3.10 or newer is needed. The one inside Blender 3.1 or newer works.")
    sys.path.insert(0, HERE)
    sys.dont_write_bytecode = True      # never run a leftover of the version before
    role = sys.argv.pop(1) if len(sys.argv) > 1 else ""
    if role == "manager":
        from farm.manager import main as manager
        return manager()
    if role != "laptop":
        sys.exit(__doc__)
    state = update_state()
    if state.get("trial"):
        if state.get("starts", 0) >= 2:     # it stopped twice before reaching the manager
            go_back(state)
            again()
        save({**state, "starts": state.get("starts", 0) + 1})
    try:
        from farm.worker import main as laptop
        code = laptop()
    except Exception:
        if update_state().get("trial"):
            traceback.print_exc()
            go_back(update_state())
            again()
        raise
    if code == RESTART:
        again()


main()
