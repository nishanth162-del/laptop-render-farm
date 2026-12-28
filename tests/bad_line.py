"""A pretend internet connection between two computers: slow, with a delay, and it breaks.

    python bad_line.py <listen port> <manager port> <control file>

The control file holds {"up": true, "speed": 2000000, "cut": 6000000}: whether the line works
at all, bytes per second, and after how many bytes a connection breaks."""
import json
import random
import socket
import sys
import threading
import time

listen, target, control = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]


def line():
    try:
        with open(control, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"up": True, "speed": 2e6, "cut": 6e6}


def carry(source, sink, left):
    try:
        while True:
            data = source.recv(32768)
            now = line()
            left[0] -= len(data)
            if not data or not now["up"] or left[0] < 0:
                break
            time.sleep(len(data) / now["speed"])
            sink.sendall(data)
    except OSError:
        pass
    for s in (source, sink):
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def serve(near):
    now = line()
    time.sleep(0.08)        # there and back takes a while
    if not now["up"]:
        near.close()
        return
    try:
        far = socket.create_connection(("127.0.0.1", target), 5)
    except OSError:
        near.close()
        return
    left = [random.randint(int(now["cut"] / 2), int(now["cut"] * 1.5))]
    back = threading.Thread(target=carry, args=(far, near, left), daemon=True)
    back.start()
    carry(near, far, left)
    back.join()
    near.close()
    far.close()


door = socket.create_server(("127.0.0.1", listen))
while True:
    caller, _ = door.accept()
    threading.Thread(target=serve, args=(caller,), daemon=True).start()
