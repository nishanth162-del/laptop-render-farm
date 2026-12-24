"""How a laptop talks to the manager: signed requests, and finding it on the network."""
import http.client
import json
import os
import secrets
import socket
import time

from .common import log, sha256, sha256_file, sign, signature_ok


class Unreachable(Exception):
    """The manager is switched off, asleep or on another network."""


class Refused(Exception):
    """The manager answered, and said no."""


class Client:
    def __init__(self, address, key, farm_id=None):
        self.set_address(address)
        self.key = key
        self.farm_id = farm_id
        self.clock = 0      # manager's clock minus ours

    def set_address(self, address):
        host, _, port = address.partition(":")
        self.host, self.port = host, int(port or 8470)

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
            raise Refused("The join code does not match. Get the laptop app again from the web page.")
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
            raise Refused(result.get("error", f"The manager answered {answer.status}."))
        return result

    def download(self, path, target, keep_going):
        """Fetch a file, checking it against its fingerprint. False if told to stop."""
        answer, link = self._send("GET", path, timeout=60)
        try:
            if answer.status != 200:
                raise Refused("The project is no longer on the manager.")
            with open(target, "wb") as f:
                while True:
                    block = answer.read(1 << 20)
                    if not block:
                        break
                    f.write(block)
                    if not keep_going():
                        return False
        except (OSError, http.client.HTTPException) as problem:
            raise Unreachable(str(problem)) from None
        finally:
            link.close()
        if sha256_file(target) != answer.getheader("X-Body"):
            raise Unreachable("The project was damaged on the way.")
        return True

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
                        return True
            except (OSError, ValueError, AttributeError, KeyError):
                pass
        return False
