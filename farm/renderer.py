"""Keeps one Blender open on the laptop and asks it for frames."""
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import time

from .common import WINDOWS, blender_command, quiet_process


class RenderFailed(Exception):
    """Blender reported a problem or crashed."""


class Stopped(Exception):
    """The render was called off: the owner is back, or the frame is no longer needed."""


UNITS = {"K": 1 / 1024, "M": 1, "G": 1024}


def freeze(process, on):
    """Hold a program exactly where it is, or let it go on. Nothing it did is lost."""
    if process is None or process.poll() is not None:
        return
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        call = getattr(ctypes.WinDLL("ntdll"), "NtSuspendProcess" if on else "NtResumeProcess")
        call.argtypes = [wintypes.HANDLE]
        call(int(process._handle))
    else:
        os.kill(process.pid, signal.SIGSTOP if on else signal.SIGCONT)


def tie_to_us(process):
    """Windows: make Blender close if the laptop app is closed or crashes."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    info = Extended()
    info.Basic.LimitFlags = 0x2000      # close everything in the job with its last handle
    if (k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and k.AssignProcessToJobObject(job, int(process._handle))):
        return lambda: k.CloseHandle(job)
    k.CloseHandle(job)
    return None


class Renderer:
    def __init__(self, blender, blend, options, folder, should_stop):
        """`should_stop()` is asked about once a second. When it says yes, Blender is
        closed at once and Stopped is raised."""
        self.should_stop = should_stop
        folder = folder.resolve()
        self.log_path = folder / "blender.log"
        self.folder = folder
        self.link = self.process = self.release = None
        self.buffer = b""
        self.kind, self.names = "CPU", []
        token = secrets.token_hex(16)
        door = socket.create_server(("127.0.0.1", 0))
        door.settimeout(0.5)
        try:
            with open(self.log_path, "wb") as log_file:
                self.process = subprocess.Popen(
                    blender_command(blender, "render_frames.py", door.getsockname()[1], token,
                                    blend, json.dumps(options)),
                    stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
                    cwd=str(folder), **quiet_process())
            if WINDOWS:
                self.release = tie_to_us(self.process)
            while self.link is None:
                self._check()
                try:
                    link, _ = door.accept()
                except socket.timeout:
                    continue
                link.settimeout(0.5)
                self.link = link
                if self._hear().get("token") != token:      # some other program knocked
                    link.close()
                    self.link, self.buffer = None, b""
            ready = self._hear()
            if "error" in ready:
                raise RenderFailed(ready["error"])
            self.kind, self.names = ready["kind"], ready["names"]
        except BaseException:
            self.close()
            raise
        finally:
            door.close()

    def _check(self):
        if self.should_stop():
            raise Stopped()
        if self.process.poll() is not None:
            raise RenderFailed(f"Blender closed unexpectedly (code {self.process.returncode}).\n"
                               + self.last_words())

    def _hear(self):
        while b"\n" not in self.buffer:
            try:
                data = self.link.recv(65536)
            except socket.timeout:
                self._check()
                continue
            except OSError:
                data = b""
            if not data:
                try:
                    self.process.wait(10)
                except subprocess.TimeoutExpired:
                    pass
                self._check()
                raise RenderFailed("Blender stopped answering.\n" + self.last_words())
            self.buffer += data
        line, _, self.buffer = self.buffer.partition(b"\n")
        return json.loads(line)

    def render(self, frame):
        """Returns (path of the picture, what is known about it)."""
        self._check()
        out = self.folder / "frame.png"
        began = time.monotonic()
        try:
            self.link.sendall((json.dumps({"frame": frame, "out": str(out)}) + "\n").encode())
        except OSError:
            pass    # Blender has gone: _hear() finds out why
        answer = self._hear()
        if "failed" in answer:
            raise RenderFailed(answer["error"] + "\n" + self.last_words())
        return out, {"seconds": time.monotonic() - began, "look": answer.get("look"),
                     "memory": round(answer.get("memory") or self.peak_memory())}

    def peak_memory(self):
        """Older Blenders only write the render memory to their log. In MB, 0 if unknown."""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(max(0, os.path.getsize(self.log_path) - 65536))
                tail = f.read().decode("utf-8", "replace")
        except OSError:
            return 0
        found = re.findall(r"Mem:[\d.]+[KMG], Peak:([\d.]+)([KMG])", tail)
        return max((float(n) * UNITS[u] for n, u in found), default=0)

    def freeze(self, on):
        freeze(self.process, on)

    def last_words(self):
        """The useful end of Blender's own log."""
        try:
            lines = self.log_path.read_text("utf-8", "replace").splitlines()
        except OSError:
            return ""
        errors = [x for x in lines if "error" in x.lower() or "out of memory" in x.lower()]
        return "\n".join((errors or lines)[-6:])[-1500:]

    def close(self):
        if self.link:
            self.link.close()
            self.link = None
        if self.process:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
        if self.release:
            self.release()
            self.release = None
