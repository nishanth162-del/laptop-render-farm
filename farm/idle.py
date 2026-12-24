"""Finds out whether somebody is using this laptop, and whether it is plugged in."""
import ctypes
import json
import os
import re
import shutil
import subprocess
import time

from .common import MAC, WINDOWS, quiet_process

# Tests put a file path here to play the part of a person using the laptop.
_FAKE = os.environ.get("FARM_FAKE_IDLE")


def _run(*command):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=10,
                              errors="replace", **quiet_process()).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


# ------------------------------------------------------------------- Windows
if WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    class _LastInput(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    class _Power(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]

    _kernel32.GetTickCount.restype = wintypes.DWORD
    _kernel32.SetThreadExecutionState.restype = wintypes.DWORD
    _kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]

    def _idle_seconds():
        info = _LastInput(ctypes.sizeof(_LastInput), 0)
        if not _user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        # Both are 32-bit counters that wrap every 49 days, so subtract within 32 bits.
        return ((_kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000

    def _on_battery():
        power = _Power()
        return bool(_kernel32.GetSystemPowerStatus(ctypes.byref(power))) and power.ACLineStatus == 0

    def _full_screen():
        """A film, a game or a presentation is filling the screen."""
        state = ctypes.c_int()
        failed = _shell32.SHQueryUserNotificationState(ctypes.byref(state))
        return not failed and state.value in (2, 3, 4)

    def _cpu_times():
        idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        if not _kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        i, k, u = ((t.dwHighDateTime << 32) | t.dwLowDateTime for t in (idle, kernel, user))
        return i, k + u     # kernel time already includes idle time

    def keep_awake(on):
        """Stop Windows from going to sleep. The screen may still switch off.
        Windows ties this to the calling thread, so always call it from the same one."""
        _kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)

# --------------------------------------------------------------------- macOS
elif MAC:
    _awake = None

    def _idle_seconds():
        times = re.findall(r'"HIDIdleTime" = (\d+)', _run("ioreg", "-c", "IOHIDSystem", "-d", "4", "-r"))
        return min(int(t) for t in times) / 1e9 if times else None

    def _on_battery():
        return "Battery Power" in _run("pmset", "-g", "batt")

    def _full_screen():
        # Video players ask macOS to keep the display on while something plays.
        return bool(re.search(r"PreventUserIdleDisplaySleep\s+1", _run("pmset", "-g", "assertions")))

    def _cpu_times():
        return None

    def keep_awake(on):
        global _awake
        if on and _awake is None:
            _awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif not on and _awake is not None:
            _awake.terminate()
            _awake.wait()
            _awake = None

# --------------------------------------------------------------------- Linux
else:
    _awake = None

    def _idle_seconds():
        out = _run("gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
                   "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                   "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime")
        match = re.search(r"uint64 (\d+)", out)
        if not match:
            match = re.match(r"\s*(\d+)\s*$", _run("xprintidle"))
        return int(match.group(1)) / 1000 if match else None

    def _on_battery():
        base = "/sys/class/power_supply"
        online = []
        for name in os.listdir(base) if os.path.isdir(base) else []:
            try:
                with open(f"{base}/{name}/online") as f:
                    online.append(f.read().strip() == "1")
            except OSError:
                pass
        return bool(online) and not any(online)

    def _full_screen():
        return False

    def _cpu_times():
        with open("/proc/stat") as f:
            t = [int(x) for x in f.readline().split()[1:9]]
        return t[3] + t[4], sum(t)

    def keep_awake(on):
        global _awake
        if on and _awake is None and shutil.which("systemd-inhibit"):
            _awake = subprocess.Popen(
                ["systemd-inhibit", "--what=idle:sleep", "--who=Laptop Render Farm", "--why=Rendering",
                 "tail", f"--pid={os.getpid()}", "-f", "/dev/null"], stderr=subprocess.DEVNULL)
        elif not on and _awake is not None:
            _awake.terminate()
            _awake.wait()
            _awake = None


# ------------------------------------------------------------------- reading

def _fake():
    try:
        with open(_FAKE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def idle_seconds():
    """Seconds since the mouse or keyboard was last touched. None if it cannot be told."""
    return _fake().get("idle", 0) if _FAKE else _idle_seconds()


def on_battery():
    return _fake().get("battery", False) if _FAKE else _on_battery()


def full_screen():
    return _fake().get("full_screen", False) if _FAKE else _full_screen()


class Load:
    """How hard the owner's own programs are working the processor and graphics card.
    Only meaningful while the farm itself is not rendering."""

    def __init__(self):
        self.last = None
        self.cpu = None
        self.gpu = 0
        self.gpu_read = 0
        self.nvidia = shutil.which("nvidia-smi")

    def reset(self):
        self.last = self.cpu = None
        self.gpu_read = 0

    def sample(self):
        """Call regularly. Averages over about ten seconds."""
        now = time.monotonic()
        times = _cpu_times() if not _FAKE else None
        if times is None:
            self.cpu = 0
        elif self.last is None:
            self.last = (now, times)
        elif now - self.last[0] >= 10:
            idle, total = times[0] - self.last[1][0], times[1] - self.last[1][1]
            self.cpu = 100 * (1 - idle / total) if total > 0 else 0
            self.last = (now, times)

    def busy(self):
        """None while still measuring."""
        if self.cpu is None:
            return None
        if self.nvidia and not _FAKE and time.monotonic() - self.gpu_read > 15:
            out = _run(self.nvidia, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits")
            self.gpu = max([int(x) for x in re.findall(r"^\s*(\d+)\s*$", out, re.M)] or [0])
            self.gpu_read = time.monotonic()
        return self.cpu > 35 or self.gpu > 35
