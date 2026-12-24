"""What a laptop has under the hood: memory, graphics memory and temperatures.
Everything here can answer "unknown" (None), and the farm copes with that."""
import glob
import json
import os
import re
import shutil

from .common import MAC, WINDOWS
from .idle import _FAKE, _fake, _run

NVIDIA = shutil.which("nvidia-smi")


def _nvidia(what):
    if not NVIDIA:
        return []
    out = _run(NVIDIA, f"--query-gpu={what}", "--format=csv,noheader,nounits")
    return [int(x) for x in re.findall(r"^\s*(\d+)\s*$", out, re.M)]


def memory():
    """Normal memory in MB."""
    if _FAKE and "memory" in _fake():
        return _fake()["memory"]
    if WINDOWS:
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (name, ctypes.c_uint64) for name in ("total", "free", "a", "b", "c", "d", "e")]

        status = Status(ctypes.sizeof(Status))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.total >> 20
        return None
    if MAC:
        out = _run("sysctl", "-n", "hw.memsize").strip()
        return int(out) >> 20 if out.isdigit() else None
    with open("/proc/meminfo") as f:
        return int(re.search(r"MemTotal:\s+(\d+)", f.read()).group(1)) >> 10


def _registry_cards():
    """Windows keeps the memory of each graphics card in its registry."""
    import winreg
    base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    cards = {}
    for n in range(16):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"{base}\\{n:04d}") as key:
                name = str(winreg.QueryValueEx(key, "DriverDesc")[0])
                size = winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")[0]
                cards[name] = int(size if isinstance(size, int) else int.from_bytes(size, "little")) >> 20
        except (OSError, ValueError, TypeError):
            continue
    return cards


def card_memory(card):
    """Memory of the card Blender renders with, in MB."""
    if _FAKE and "card_memory" in _fake():
        return _fake()["card_memory"]
    if card["kind"] == "CPU":
        return None
    if card["kind"] in ("OPTIX", "CUDA"):
        return min(_nvidia("memory.total"), default=None)
    if card["kind"] == "METAL":     # shared with everything else on a Mac
        total = memory()
        return total * 7 // 10 if total else None
    if WINDOWS:
        for name, size in _registry_cards().items():
            if any(name in x or x in name for x in card["names"]) and size:
                return size
    sizes = []
    for path in glob.glob("/sys/class/drm/card*/device/mem_info_vram_total"):
        with open(path) as f:
            sizes.append(int(f.read()) >> 20)
    return max(sizes, default=None)


# -------------------------------------------------------------- temperatures

class _WindowsZones:
    """Windows' own thermal readings. Many laptops offer them, not all."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.c = ctypes
        self.pdh = ctypes.WinDLL("pdh")
        self.query, self.counter = wintypes.HANDLE(), wintypes.HANDLE()

        class Value(ctypes.Structure):
            _fields_ = [("status", wintypes.DWORD), ("pad", wintypes.DWORD), ("value", ctypes.c_double)]

        class Item(ctypes.Structure):
            _fields_ = [("name", ctypes.c_wchar_p), ("value", Value)]

        self.Item = Item
        self.DWORD = wintypes.DWORD
        self.pdh.PdhAddEnglishCounterW.argtypes = [
            wintypes.HANDLE, ctypes.c_wchar_p, ctypes.c_size_t, ctypes.c_void_p]
        self.pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        self.pdh.PdhGetFormattedCounterArrayW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        self.good = (not self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query))
                     and not self.pdh.PdhAddEnglishCounterW(
                         self.query, r"\Thermal Zone Information(*)\Temperature", 0,
                         ctypes.byref(self.counter)))

    def read(self):
        c = self.c
        if not self.good or self.pdh.PdhCollectQueryData(self.query):
            return None
        size, count = self.DWORD(0), self.DWORD(0)
        double = 0x200
        self.pdh.PdhGetFormattedCounterArrayW(self.counter, double, c.byref(size), c.byref(count), None)
        if not size.value:
            return None
        raw = c.create_string_buffer(size.value)
        if self.pdh.PdhGetFormattedCounterArrayW(self.counter, double, c.byref(size), c.byref(count), raw):
            return None
        items = c.cast(raw, c.POINTER(self.Item))
        degrees = [items[i].value.value - 273 for i in range(count.value)]     # they are in kelvin
        return max((d for d in degrees if 1 < d < 125), default=None)


_zones = None


def _processor():
    global _zones
    if WINDOWS:
        try:
            _zones = _zones or _WindowsZones()
            return _zones.read()
        except (OSError, AttributeError):
            return None
    if MAC:
        return None
    degrees = []
    for name in glob.glob("/sys/class/hwmon/hwmon*/name"):
        try:
            with open(name) as f:
                if f.read().strip() not in ("coretemp", "k10temp", "zenpower"):
                    continue
            for path in glob.glob(os.path.dirname(name) + "/temp*_input"):
                with open(path) as f:
                    degrees.append(int(f.read()) / 1000)
        except (OSError, ValueError):
            continue
    return max((d for d in degrees if 1 < d < 125), default=None)


def temperatures():
    """{'card': 71, 'processor': 80}, with None for what this laptop does not tell."""
    if _FAKE:
        now = _fake()
        return {"card": now.get("card_heat"), "processor": now.get("processor_heat")}
    processor = _processor()
    return {"card": max(_nvidia("temperature.gpu"), default=None),
            "processor": round(processor) if processor is not None else None}


if __name__ == "__main__":
    print(json.dumps({"memory": memory(), "temperatures": temperatures(),
                      "cards": _registry_cards() if WINDOWS else {}}))
