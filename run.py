"""Starts the farm: `python run.py manager` or `python run.py laptop`."""
import os
import sys

if sys.version_info < (3, 10):
    sys.exit("Python 3.10 or newer is needed. The one inside Blender 3.1 or newer works.")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
role = sys.argv.pop(1) if len(sys.argv) > 1 else ""
if role == "manager":
    from farm.manager import main
elif role == "laptop":
    from farm.worker import main
else:
    sys.exit(__doc__)
main()
