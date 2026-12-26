# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
from group import PIS, Group


class Roles(Group):
    def with_backup(self):
        """Adds a video and returns the backup Pi and the other slave, once the backup has all videos."""
        self.add_video("a.mp4", 4)
        self.wait_for(lambda: self.overview()["nodes"][self.overview()["backup"]]["backup"] == [2, 2], "a full backup")
        backup = self.overview()["backup"]
        return backup, "pi-3" if backup == "pi-2" else "pi-2"

    def test_move_master(self):
        """Another Pi becomes the master with everything, and the rest follows."""
        self.add_video("a.mp4", 4)
        before = self.overview()
        self.do("pi-master", "promote", {"node": "pi-2"})
        self.wait_for(lambda: self.overview("pi-2")["master"] == "pi-2" and self.online("pi-2") == sorted(PIS), "pi-2 as the master", 60)
        after = self.overview("pi-2")
        self.assertEqual((set(after["files"]), after["screens"]), (set(before["files"]), before["screens"]))
        self.wait_for(lambda: self.node("pi-master")["role"] == "slave", "the old master as a slave")

    def test_broken_master(self):
        """The backup takes over from a dead master, which can come back as a slave."""
        backup, other = self.with_backup()
        before = self.overview()
        self.stop("pi-master")
        self.wait_for(lambda: not self.node(backup)["online"], "the slave to notice")
        self.do(backup, "setup", {"role": "master"})
        self.wait_for(lambda: self.overview(backup)["master"] == backup, "the backup as the master")
        self.assertEqual(set(self.overview(backup)["files"]), set(before["files"]))
        self.do(backup, "add", {"host": other})
        self.start("pi-master")
        self.wait_for(lambda: self.node("pi-master")["role"] == "master", "the old master")
        self.do(backup, "add", {"host": "pi-master"})
        self.wait_for(lambda: self.online(backup) == sorted(PIS), "the whole group")

    def test_reinstalled_master(self):
        """An empty new master with the same name does not make the backup delete its copies."""
        backup, _ = self.with_backup()
        self.run_on("pi-master", "python3", "-c", """if 1:
            import json, os, shutil
            shutil.rmtree("/data/media")
            os.remove("/data/settings.json")
            c = json.load(open("/data/config.json"))
            c.pop("key", 0), c.pop("token", 0)
            json.dump(c, open("/data/config.json", "w"))""")
        self.restart("pi-master")
        self.wait_for(lambda: not self.overview()["files"] and len(self.overview()["waiting"]) == 2, "an empty master")
        self.assertEqual(len(self.run_on(backup, "ls", "/data/cache").split()), 2)
        self.do(backup, "setup", {"role": "master"})
        self.wait_for(lambda: set(self.overview(backup)["files"]) == {"pisync-test.mp4", "a.mp4"}, "all videos on the backup")

    def test_split(self):
        """A Pi leaves the group as its own master, keeps what it plays, and can come back."""
        self.refused("pi-master", "split", {"node": "pi-master"})
        self.add_video("a.mp4", 4)
        self.assign("pi-3", 0, "a.mp4")
        self.wait_for(lambda: self.screen("pi-3")["file"] == "a.mp4" and self.screen("pi-3")["message"] == "playing", "a.mp4")
        self.do("pi-master", "split", {"node": "pi-3"})
        self.wait_for(lambda: self.node("pi-3")["role"] == "master" and list(self.overview("pi-3")["nodes"]) == ["pi-3"], "pi-3 on its own")
        self.wait_for(lambda: sorted(self.overview()["nodes"]) == ["pi-2", "pi-master"], "the group without pi-3")
        self.wait_for(lambda: self.screen("pi-3", master="pi-3")["file"] == "a.mp4", "the same video")
        self.do("pi-master", "add", {"host": "pi-3"})
        self.wait_for(lambda: self.online() == sorted(PIS), "pi-3 back in the group")
        self.do("pi-2", "setup", {"role": "alone"})
        self.wait_for(lambda: self.node("pi-2")["role"] == "master" and "pi-2" not in self.overview()["nodes"], "pi-2 on its own")
