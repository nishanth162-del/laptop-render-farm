"""Tells your phone when a render finishes or something needs you.

Uses ntfy (ntfy.sh), a free app that needs no account. The manager posts a short
message under a long random name, and phones that follow that name show it. It is off
until somebody turns it on, because the messages pass through ntfy's server."""
import json
import queue
import secrets
import ssl
import threading
import time
import urllib.request

from .common import log

QUIET = 30 * 60         # seconds before the same problem may be reported again


class Alerts:
    def __init__(self, manager):
        self.manager = manager
        self.settings = manager.config.setdefault("alerts", {
            "on": False, "server": "https://ntfy.sh", "topic": "", "finished": True, "problem": True})
        self.queue = queue.Queue()
        self.told = {}
        self.error = ""
        threading.Thread(target=self.loop, daemon=True).start()

    def view(self):
        return {**self.settings, "error": self.error}

    def change(self, action, data):
        if action == "settings":
            for name in ("on", "finished", "problem"):
                if type(data.get(name)) is bool:
                    self.settings[name] = data[name]
            if self.settings["on"] and not self.settings["topic"]:
                self.settings["topic"] = "renderfarm-" + secrets.token_hex(10)
            self.manager.write_config()
        elif action == "test" and self.settings["on"]:
            self.queue.put(("Render farm", "Alerts work. You will hear from me here.", 3))
        return self.view()

    def send(self, kind, subject, title, text):
        """`subject` is what it is about, so that one thing does not ring the phone all night."""
        if not self.settings["on"] or not self.settings.get(kind):
            return
        now = time.time()
        if kind == "problem" and now - self.told.get(subject, 0) < QUIET:
            return
        self.told[subject] = now
        self.queue.put((title, text, 4 if kind == "problem" else 3))

    def loop(self):
        while True:
            title, text, priority = self.queue.get()
            for wait in (5, 30, 120, 0):
                self.error = self.post(title, text, priority)
                if not self.error or not wait:
                    break
                time.sleep(wait)
            if self.error:
                log(f"The phone alert was not sent: {self.error}")

    def post(self, title, text, priority):
        body = json.dumps({"topic": self.settings["topic"], "title": title[:200], "message": text[:1000],
                           "priority": priority}).encode()
        try:
            request = urllib.request.Request(self.settings["server"] + "/", body,
                                             {"Content-Type": "application/json", "User-Agent": "render-farm"})
            with urllib.request.urlopen(request, timeout=20, context=certificates()):
                return ""
        except (OSError, ValueError) as problem:
            return str(problem)


def certificates():
    """Blender's Python on Mac and Linux brings its own list of trusted sites."""
    context = ssl.create_default_context()
    if not context.cert_store_stats()["x509_ca"]:
        try:
            import certifi
            context.load_verify_locations(certifi.where())
        except ImportError:
            pass
    return context
