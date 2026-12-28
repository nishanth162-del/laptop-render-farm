"""Private network apps, for laptops that are not on the same Wi-Fi.

Tailscale and NetBird give each of your laptops a fixed private address that works
from anywhere, and encrypt everything between them. Nothing is opened to the internet.
The farm only asks the app for this computer's address."""
import ipaddress
import os
import re
import shutil
from pathlib import Path

from .common import MAC, WINDOWS
from .idle import _run

SHARED = ipaddress.ip_network("100.64.0.0/10")      # both apps hand out addresses from here

APPS = {
    "Tailscale": (["tailscale", "ip", "-4"], "Tailscale/tailscale.exe",
                  "/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
    "NetBird": (["netbird", "status", "--ipv4"], "NetBird/netbird.exe", "/usr/local/bin/netbird"),
}


def _program(command, windows, mac):
    found = shutil.which(command)
    if found:
        return found
    if WINDOWS:
        for var in ("ProgramFiles", "ProgramW6432"):
            place = Path(os.environ.get(var, "C:/Program Files")) / windows
            if place.is_file():
                return str(place)
    if MAC and os.path.exists(mac):
        return mac
    return None


def apps():
    """[{'app': 'Tailscale', 'address': '100.101.102.103'}]. The address is None when the
    app is installed but not connected."""
    if os.environ.get("FARM_PRIVATE_ADDRESS"):      # for tests
        return [{"app": "Tailscale", "address": os.environ["FARM_PRIVATE_ADDRESS"]}]
    found = []
    for app, (command, windows, mac) in APPS.items():
        program = _program(command[0], windows, mac)
        if program:
            address = None
            for word in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", _run(program, *command[1:])):
                try:
                    ip = ipaddress.ip_address(word)
                except ValueError:
                    continue
                if ip in SHARED or ip.is_private:
                    address = word
                    break
            found.append({"app": app, "address": address})
    return found
