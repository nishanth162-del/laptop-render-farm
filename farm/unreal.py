"""Optional: renders Unreal Engine projects on laptops that have Unreal installed.
Nothing in here is used for Blender projects."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from .common import WINDOWS, quiet_process, read_json, write_json
from .renderer import RenderFailed, Stopped, freeze, tie_to_us

SCRIPT = Path(__file__).resolve().parent.parent / "blender_scripts" / "render_unreal.py"


def find():
    """{'5.4': 'C:/.../UnrealEditor.exe', ...}"""
    editor = "Engine/Binaries/Win64/UnrealEditor-Cmd.exe" if WINDOWS else "Engine/Binaries/Linux/UnrealEditor"
    folders = [Path(x) for x in os.environ.get("FARM_UNREAL", "").split(os.pathsep) if x]
    if WINDOWS:
        listed = read_json(Path(os.environ.get("ProgramData", "C:/ProgramData"))
                           / "Epic/UnrealEngineLauncher/LauncherInstalled.dat") or {}
        folders += [Path(x["InstallLocation"]) for x in listed.get("InstallationList", [])
                    if str(x.get("AppName", "")).startswith("UE_")]
        folders += Path(os.environ.get("ProgramFiles", "C:/Program Files")).glob("Epic Games/UE_*")
    found = {}
    for folder in folders:
        version = read_json(folder / "Engine/Build/Build.version") or {}
        if (folder / editor).is_file() and "MajorVersion" in version:
            found.setdefault(f"{version['MajorVersion']}.{version['MinorVersion']}", str(folder / editor))
    return found


class UnrealRenderer:
    """Starts the Unreal editor for one run of frames at a time."""
    kind, names = "GPU", []

    def __init__(self, editor, project, options, folder, should_stop):
        self.editor, self.project, self.options = editor, Path(project).resolve(), options
        self.folder, self.should_stop = folder.resolve(), should_stop
        self.process = self.release = None

    def freeze(self, on):
        freeze(self.process, on)

    def render(self, frames):
        """Yields (frame, picture, report) as soon as each picture is ready."""
        out = self.folder / "unreal"
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        report = self.folder / "unreal-report.json"
        report.unlink(missing_ok=True)
        plan = self.folder / "unreal-plan.json"
        write_json(plan, {"map": self.options["map"], "sequence": self.options["sequence"],
                          "width": self.options["width"], "height": self.options["height"],
                          "first": frames[0], "last": frames[-1],
                          "folder": out.as_posix(), "report": report.as_posix()})
        log_path = self.folder / "unreal.log"
        with open(log_path, "wb") as log_file:
            self.process = subprocess.Popen(
                [self.editor, str(self.project), self.options["map"], f"-ExecutePythonScript={SCRIPT.as_posix()}",
                 "-EnablePlugins=MovieRenderPipeline,PythonScriptPlugin,EditorScriptingUtilities",
                 "-unattended", "-nosplash", "-nopause", "-notexturestreaming", "-stdout", "-FullStdOutLogOutput"],
                stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT, cwd=str(self.folder),
                env={**os.environ, "FARM_UNREAL_PLAN": str(plan)}, **quiet_process())
        if WINDOWS:
            self.release = tie_to_us(self.process)
        waiting, last = list(frames), time.monotonic()
        while waiting:
            if self.should_stop():
                raise Stopped()
            ended = self.process.poll() is not None or report.exists()
            # A picture is complete once the next one has been started, or Unreal is done.
            while waiting and self.path(out, waiting[0]).exists() and (
                    ended or len(waiting) > 1 and self.path(out, waiting[1]).exists()):
                frame, now = waiting.pop(0), time.monotonic()
                yield frame, self.path(out, frame), {"seconds": now - last, "look": None, "memory": 0}
                last = now
            if ended and waiting and not self.path(out, waiting[0]).exists():
                problem = (read_json(report) or {}).get("error") or "Unreal closed before every frame was done."
                raise RenderFailed(f"{problem}\n{self.last_words(log_path)}")
            time.sleep(0.5)
        self.close()

    @staticmethod
    def path(out, frame):
        return out / f"frame_{frame:06d}.png"

    @staticmethod
    def last_words(path):
        lines = path.read_text("utf-8", "replace").splitlines()
        errors = [x for x in lines if "Error:" in x]
        return "\n".join((errors or lines)[-6:])[-1200:]

    def close(self):
        if self.process:
            if self.process.poll() is None and self.should_stop():
                self.process.kill()
            try:
                self.process.wait(60)       # let it close by itself after its last frame
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.release:
            self.release()
            self.release = None


def project_info(text):
    """Engine version named in a .uproject file, like 5.4. None for a self-built engine."""
    try:
        version = str(json.loads(text).get("EngineAssociation", ""))
    except ValueError:
        return None
    parts = version.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 and all(p.isdigit() for p in parts[:2]) else None
