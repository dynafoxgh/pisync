# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
"""Starts a fresh group of three simulated Pis for every test. Needs only Docker and Python."""
import http.client
import json
import os
import socket
import subprocess
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIS = ("pi-master", "pi-2", "pi-3")
SCREENS = (("pi-master", 0), ("pi-master", 1), ("pi-2", 0), ("pi-3", 0))
COMPOSE = ["docker", "compose", "-f", str(ROOT / "simulate/compose.yaml"), "-f", str(ROOT / "tests/compose.yaml")]


def build():
    """Builds the image the tests run in. Quick when nothing changed."""
    subprocess.run([*COMPOSE, "build", "--quiet"], check=True)


def free_ports(count):
    socks = [socket.socket() for _ in range(count)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


class Group(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build()

    def setUp(self):
        self.cookies = {}
        self.ports = dict(zip(PIS, free_ports(3)))
        self.env = {**os.environ, **{f"PORT_{i}": str(p) for i, p in enumerate(self.ports.values(), 1)}}
        self.project = "pisync-" + self._testMethodName.replace("_", "-")
        self.addCleanup(self.stop_group)
        self.compose("up", "-d", "--no-build")
        self.wait_for(lambda: len(self.online()) == 3 and all(s["message"] == "playing" for s in self.all_screens()),
                      "three Pis that play", 60)

    def stop_group(self):
        result = self._outcome.result
        if any(test is self for test, _ in result.failures + result.errors):
            for args in (("ps", "-a"), ("logs", "--tail", "60")):
                print(self.compose(*args, check=False).decode(errors="replace"), flush=True)
        self.compose("down", "-v", "-t", "1", check=False)

    # ---- Docker
    def compose(self, *args, check=True):
        r = subprocess.run([*COMPOSE, "-p", self.project, *args], capture_output=True, env=self.env)
        if check and r.returncode:
            self.fail(f"docker compose {args[0]}: {r.stderr.decode(errors='replace')}")
        return r.stdout

    def run_on(self, pi, *command):
        return self.compose("exec", "-T", pi, *command)

    def stop(self, pi):
        self.compose("stop", "-t", "1", pi)

    def start(self, pi):
        self.compose("start", pi)

    def restart(self, pi):
        self.compose("restart", "-t", "1", pi)

    # ---- the web page of a Pi
    def call(self, pi, method, path, body=None, headers=None):
        """Returns the status and the answer. Remembers the login of each Pi."""
        headers = dict(headers or {})
        if pi in self.cookies:
            headers["Cookie"] = self.cookies[pi]
        c = http.client.HTTPConnection("127.0.0.1", self.ports[pi], timeout=30)
        try:
            c.request(method, path, body, headers)
            r = c.getresponse()
            data = r.read()
        finally:
            c.close()
        if r.getheader("Set-Cookie"):
            self.cookies[pi] = r.getheader("Set-Cookie").split(";")[0]
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data

    def get(self, pi, path):
        return self.call(pi, "GET", path)

    def put(self, pi, name, body=None):
        return self.call(pi, "PUT", "/api/" + name, json.dumps(body or {}))

    def do(self, pi, name, body=None):
        """A change that has to work."""
        status, answer = self.put(pi, name, body)
        self.assertEqual(status, 200, (name, answer))
        return answer

    def refused(self, pi, name, body=None, status=400):
        self.assertEqual(self.put(pi, name, body)[0], status, (name, body))

    # ---- what the group is doing
    def overview(self, pi="pi-master"):
        return self.get(pi, "/api/overview")[1]

    def node(self, pi):
        return self.get(pi, "/api/node")[1]

    def online(self, pi="pi-master"):
        return sorted(name for name, n in self.overview(pi)["nodes"].items() if n["online"])

    def screen(self, name, index=0, master="pi-master"):
        return self.overview(master)["nodes"][name]["screens"][index]

    def all_screens(self):
        return [s for n in self.overview()["nodes"].values() for s in n["screens"]]

    def wait_for(self, condition, what, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if condition():
                    return
            except (OSError, http.client.HTTPException, LookupError, TypeError):
                pass        # a Pi that is starting or moving
            time.sleep(0.5)
        for pi in self.ports:
            try:
                print(pi, self.node(pi), self.get(pi, "/api/overview"))
            except (OSError, http.client.HTTPException) as e:
                print(pi, repr(e))
        self.fail(f"Waited {timeout} s for: {what}")

    # ---- files
    def make(self, name, source, *options):
        """Makes a video or photo with ffmpeg and returns its bytes."""
        self.run_on("screens", "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, *options, "/tmp/" + name)
        return self.run_on("screens", "cat", "/tmp/" + name)

    def upload(self, name, data, pi="pi-master"):
        return self.call(pi, "PUT", "/api/upload?name=" + name, data)[0]

    def add_video(self, name, seconds):
        data = self.make(name, "testsrc2=s=640x360:r=30", "-t", str(seconds), "-pix_fmt", "yuv420p", "-g", "30")
        self.assertEqual(self.upload(name, data), 200)

    def add_photo(self, name):
        self.assertEqual(self.upload(name, self.make(name, "testsrc2=s=2500x1500", "-frames:v", "1")), 200)

    def add_playlist(self, name, *items):
        items = [{"file": f, "seconds": s} if s else {"file": f} for f, s in items]
        return self.do("pi-master", "playlist", {"id": None, "name": name, "items": items})["id"]

    def assign(self, node, index, play):
        self.do("pi-master", "assign", {"node": node, "index": index, "file": play})

    def settings(self, **changes):
        now = self.overview()
        self.do("pi-master", "settings", {"hwdec": now["hwdec"], "backup": now["backup"], **changes})
