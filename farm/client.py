"""How a laptop talks to the manager: signed requests, and finding it on the network."""
import http.client
import json
import os
import secrets
import socket
import time

from .common import DEFAULT_PORT, log, sha256, sha256_file, sign, signature_ok

PIECE = 4 << 20         # large files travel in pieces, so a dropped connection costs little


class Unreachable(Exception):
    """The manager is switched off, asleep or on another network."""


class Refused(Exception):
    """The manager answered, and said no."""

    def __init__(self, text, status=400):
        super().__init__(text)
        self.status = status


class CalledOff(Exception):
    """Whoever asked for a transfer no longer wants it."""


class Client:
    def __init__(self, address, key, farm_id=None, others=()):
        self.set_address(address)
        self.addresses = list(dict.fromkeys([self.address, *others]))
        self.key = key
        self.farm_id = farm_id
        self.clock = 0      # manager's clock minus ours

    def set_address(self, address):
        host, _, port = address.partition(":")
        self.host, self.port = host, int(port or DEFAULT_PORT)

    @property
    def address(self):
        return f"{self.host}:{self.port}"

    def _send(self, method, path, body=None, file=None, timeout=20):
        """Returns (response, connection) once the manager has proved who it is."""
        digest = sha256_file(file) if file else sha256(body or b"")
        size = os.path.getsize(file) if file else len(body or b"")
        for attempt in (1, 2):
            stamp, nonce = str(int(time.time() + self.clock)), secrets.token_hex(12)
            headers = {
                "X-Time": stamp, "X-Nonce": nonce, "X-Body": digest, "Content-Length": str(size),
                "X-Sign": sign(self.key, "request", method, path, stamp, nonce, digest)}
            link = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
            stream = open(file, "rb") if file else None
            try:
                link.request(method, path, body=stream or body or b"", headers=headers)
                answer = link.getresponse()
            except (OSError, http.client.HTTPException) as problem:
                link.close()
                raise Unreachable(str(problem)) from None
            finally:
                if stream:
                    stream.close()
            if answer.status == 401 and attempt == 1 and answer.getheader("X-Now", "").isdigit():
                self.clock = int(answer.getheader("X-Now")) - time.time()   # clocks differ: try once more
                link.close()
                continue
            break
        if answer.status == 401:
            link.close()
            raise Refused("The join code does not match. Get the laptop app again from the web page.", 401)
        if not signature_ok(answer.getheader("X-Sign"), self.key, "answer", nonce,
                            answer.status, answer.getheader("X-Body")):
            link.close()
            raise Refused(f"Something at {self.address} answered, but it is not your render farm.")
        return answer, link

    def call(self, method, path, data=None, file=None, timeout=20):
        body = json.dumps(data).encode() if data is not None else None
        answer, link = self._send(method, path, body, file, timeout)
        try:
            raw = answer.read()
        except (OSError, http.client.HTTPException) as problem:
            raise Unreachable(str(problem)) from None
        finally:
            link.close()
        if sha256(raw) != answer.getheader("X-Body"):
            raise Unreachable("The answer was damaged on the way.")
        result = json.loads(raw)
        if answer.status != 200:
            raise Refused(result.get("error", f"The manager answered {answer.status}."), answer.status)
        return result

    # ------------------------------------------------- large files, in pieces

    def persist(self, step, keep_going=lambda: True):
        """Do `step`, and again whenever the connection drops, until it works."""
        waits = iter([1, 2, 5, 10, 20])
        while True:
            try:
                return step()
            except Unreachable:
                until = time.monotonic() + next(waits, 30)
                while time.monotonic() < until:
                    if not keep_going():
                        raise CalledOff() from None
                    time.sleep(0.2)
                self.reach()

    def download(self, path, target, size, digest, keep_going, progress=lambda part: None):
        """Fetch a file. After a dropped connection, or a restart, it goes on where it was."""
        part = target.with_name(target.name + ".part")

        def fetch(have):
            answer, link = self._send("GET", f"{path}?from={have}&size={PIECE}", timeout=30)
            try:
                raw = answer.read()
            except (OSError, http.client.HTTPException) as problem:
                raise Unreachable(str(problem)) from None
            finally:
                link.close()
            if answer.status != 200:
                raise Refused("The project is no longer on the manager.", answer.status)
            if not raw or sha256(raw) != answer.getheader("X-Body"):
                raise Unreachable("A piece was damaged on the way.")
            return raw

        have = part.stat().st_size if part.exists() else 0
        while have < size:
            if not keep_going():
                raise CalledOff()
            raw = self.persist(lambda: fetch(have), keep_going)
            with open(part, "ab") as f:
                f.write(raw)
            have += len(raw)
            progress(have / size)
        if have != size or sha256_file(part) != digest:
            part.unlink()
            raise Unreachable("The project was damaged on the way.")
        os.replace(part, target)

    def upload(self, path, file, progress=lambda part: None):
        """Send a file with a request. The manager keeps the pieces that arrived, so the
        next try after an Unreachable only sends what is missing."""
        size = os.path.getsize(file)
        if size <= PIECE:
            return self.call("POST", path, file=file, timeout=60)
        name = sha256_file(file)
        have = self.call("GET", f"/api/w/incoming/{name}", timeout=30)["have"]
        with open(file, "rb") as f:
            while have < size:
                f.seek(have)
                answer, link = self._send("POST", f"/api/w/piece/{name}?at={have}", f.read(PIECE), timeout=60)
                try:
                    raw = answer.read()
                except (OSError, http.client.HTTPException) as problem:
                    raise Unreachable(str(problem)) from None
                finally:
                    link.close()
                result = json.loads(raw)
                if answer.status != 200:
                    raise Refused(result.get("error", "Refused."), answer.status)
                have = result["have"]
                progress(have / size)
        return self.call("POST", f"{path}{'&' if '?' in path else '?'}upload={name}", timeout=60)

    # ------------------------------------------------------ finding the manager

    def learn(self, addresses):
        """The manager told us where it can be reached. Keep older addresses as a last resort."""
        self.addresses = list(dict.fromkeys([*addresses, *self.addresses]))[:8]

    def reach(self):
        """Look for the manager at every address we know: the one at home, and the one that
        works from anywhere. Signatures show that it is really ours."""
        for address in list(self.addresses):
            tried = Client(address, self.key, self.farm_id)
            tried.clock = self.clock
            try:
                tried.call("GET", "/api/w/hello", timeout=6)
            except (Unreachable, Refused):
                continue
            if address != self.address:
                log(f"Found the manager at {address}.")
                self.set_address(address)
            self.clock = tried.clock
            return True
        return self.find()

    def find(self):
        """The manager's address can change when the router restarts. Ask the network."""
        if not self.farm_id:
            return False
        nonce = secrets.token_hex(12)
        question = json.dumps({"find": self.farm_id, "nonce": nonce}).encode()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.settimeout(2)
            try:
                s.sendto(question, ("255.255.255.255", self.port))
                until = time.monotonic() + 2
                while time.monotonic() < until:
                    raw, sender = s.recvfrom(1000)
                    reply = json.loads(raw)
                    if signature_ok(reply.get("sign"), self.key, "here", nonce, reply.get("port")):
                        found = f"{sender[0]}:{int(reply['port'])}"
                        if found != self.address:
                            log(f"The manager moved to {found}.")
                            self.set_address(found)
                            self.learn([found])
                        return True
            except (OSError, ValueError, AttributeError, KeyError):
                pass
        return False
