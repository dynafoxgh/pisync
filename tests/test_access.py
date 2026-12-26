# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
import io
import json
import zipfile

from group import PIS, ROOT, Group

PASSWORD = "test-password"


class Access(Group):
    def set_password(self):
        self.do("pi-master", "password", {"password": PASSWORD})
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
        self.do("pi-master", "approve", {"token": self.overview()["waiting"][0]["token"], "ok": True})
        self.wait_for(lambda: not self.overview()["waiting"] and self.online() == sorted(PIS), "pi-3 to be let in")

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
