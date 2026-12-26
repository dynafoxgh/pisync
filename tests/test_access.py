# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
import io
import json
import socket
import time
import zipfile

from group import PIS, ROOT, Group

PASSWORD = "test-password"


class Access(Group):
    def set_password(self):
        nodes = self.overview()["nodes"]
        self.do("pi-master", "password", {"password": PASSWORD, "keep": [[p, nodes[p]["ip"]] for p in PIS[1:]]})
        self.wait_for(lambda: all(self.node(p)["protected"] for p in PIS), "a password on every Pi")

    def test_password(self):
        """Without the password nothing can be read or changed, on any Pi."""
        self.refused("pi-master", "password", {"password": "abc"})
        key = json.loads(self.run_on("pi-master", "cat", "/data/settings.json"))["key"]
        self.set_password()
        self.assertEqual(self.online(), sorted(PIS))        # setting it does not log you out

        self.cookies.clear()
        for path in ("/api/overview", "/api/export", "/api/app", "/api/handover", "/api/preview?index=0", "/media/pisync-test.mp4"):
            self.assertEqual(self.get("pi-master", path)[0], 401, path)
        self.assertEqual(self.call("pi-master", "GET", "/api/overview", headers={"X-Pisync-Key": key})[0], 401, "old key")
        self.assertEqual(self.upload("x.mp4", b"x"), 401)
        for change in ("restart", "assign", "settings", "schedule", "import", "command", "split", "update"):
            self.refused("pi-master", change, status=401)
        self.refused("pi-2", "takeover", status=401)
        self.refused("pi-2", "setup", {"role": "master"})       # says that it needs the password
        self.assertEqual(self.node("pi-2")["role"], "slave")

        self.refused("pi-master", "login", {"password": "wrong"})
        self.assertFalse(self.cookies)
        self.do("pi-master", "login", {"password": PASSWORD})
        self.do("pi-2", "login", {"password": PASSWORD})
        self.assertTrue(self.node("pi-2")["login"])
        self.wait_for(lambda: self.online() == sorted(PIS), "all Pis with the new key")

    def test_reset_password(self):
        """A forgotten password can be removed on the master, and nothing gets lost."""
        before = self.overview()
        self.set_password()
        self.cookies.clear()
        self.run_on("pi-master", "python3", "/app/pisync.py", "/data/config.json", "reset-password")
        self.restart("pi-master")
        self.wait_for(lambda: all(not self.node(p)["protected"] for p in PIS), "no password anywhere")
        self.wait_for(lambda: self.online() == sorted(PIS), "the whole group")
        after = self.overview()
        self.assertEqual((after["screens"], after["files"], after["waiting"]), (before["screens"], before["files"], before["waiting"]))

    def test_unknown_pi(self):
        """With a password, a Pi the master doesn't know has to be let in."""
        self.set_password()
        self.run_on("pi-3", "python3", "-c", """if 1:
            import json, os
            os.remove("/data/last-state.json")
            c = json.load(open("/data/config.json"))
            c.pop("key", 0), c.pop("token", 0)
            json.dump(c, open("/data/config.json", "w"))""")
        self.restart("pi-3")
        self.wait_for(lambda: len(self.overview()["waiting"]) == 1, "pi-3 to ask")
        self.do("pi-master", "approve", {"id": self.overview()["waiting"][0]["id"], "ok": True})
        self.wait_for(lambda: not self.overview()["waiting"] and self.online() == sorted(PIS), "pi-3 to be let in")

    def test_first_password(self):
        """Only the Pis that were chosen stay connected when the first password is set."""
        def visit():
            return self.call("pi-master", "PUT", "/api/report", json.dumps({"name": "visitor", "screens": []}),
                             {"X-Pisync-Token": "visitor-token"})[1]
        self.assertIn("key", visit())
        ip = self.overview()["nodes"]["pi-2"]["ip"]
        self.do("pi-master", "password", {"password": PASSWORD, "keep": [["pi-2", ip], ["pi-3", ip]]})    # wrong address for pi-3
        self.assertEqual(visit(), {"waiting": True})
        self.wait_for(lambda: self.node("pi-2")["protected"] and self.online() == ["pi-2", "pi-master"], "only pi-2 to stay")
        self.wait_for(lambda: {w["name"] for w in self.overview()["waiting"]} >= {"pi-3"}, "pi-3 to ask")
        self.assertNotIn("visitor-token", json.dumps(self.overview()))
        for w in self.overview()["waiting"]:
            self.do("pi-master", "approve", {"id": w["id"], "ok": w["name"] == "pi-3"})
        self.wait_for(lambda: self.online() == sorted(PIS), "pi-3 to be let in")
        self.assertEqual(visit(), {"waiting": True})

    def test_bad_request(self):
        """A negative length does not make a Pi read without end."""
        for path in ("restart", "upload?name=a.mp4", "login"):
            with socket.create_connection(("127.0.0.1", self.ports["pi-master"]), timeout=10) as s:
                s.sendall(f"PUT /api/{path} HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n".encode())
                self.assertIn(b" 400 ", s.recv(100), path)

    def test_power_cut(self):
        """Files that were cut off halfway are cleaned up, and a damaged copy of the state is ignored."""
        with socket.create_connection(("127.0.0.1", self.ports["pi-master"])) as s:
            s.sendall(b"PUT /api/upload?name=a.mp4 HTTP/1.1\r\nHost: x\r\nContent-Length: 90000000\r\n\r\n" + b"x" * 3_000_000)
            time.sleep(1)
            self.compose("kill", "pi-master")
        self.run_on("pi-2", "sh", "-c", ": > /data/last-state.json; echo '{' > /data/updated.json; touch /data/cache/.dl-x")
        self.start("pi-master")
        self.restart("pi-2")
        self.wait_for(lambda: self.online() == sorted(PIS) and self.screen("pi-2")["message"] == "playing", "everything to play again")
        self.assertEqual(self.run_on("pi-master", "ls", "-A", "/data/media").split(), [b"pisync-test.mp4"])
        self.assertTrue(json.loads(self.run_on("pi-2", "cat", "/data/last-state.json")))
        self.wait_for(lambda: b".dl-x" not in self.run_on("pi-2", "ls", "-A", "/data/cache"), "the download to be cleaned up")

    def test_update(self):
        """An update needs a password and a working program, and reaches every Pi."""
        program = (ROOT / "pisync.py").read_text(encoding="utf-8")

        def pack(text):
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as z:
                z.writestr("pisync-main/pisync.py", text)
                z.writestr("pisync-main/index.html", (ROOT / "index.html").read_text(encoding="utf-8"))
            return data.getvalue()

        def update(data):
            return self.call("pi-master", "PUT", "/api/update", data)
        self.assertEqual(update(pack(program + "\n# newer\n"))[0], 400, "without a password")
        self.set_password()
        for bad in (b"not a zip", pack(program + "\nbroken(")):
            self.assertEqual(update(bad)[0], 400)
        status, answer = update(pack(program + "\n# newer\n"))
        self.assertEqual(status, 200, answer)
        self.wait_for(lambda: self.online() == sorted(PIS)
                      and {n["version"] for n in self.overview()["nodes"].values()} == {answer["version"]}, "the update on every Pi", 60)
