# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
import copy
import time
from datetime import datetime, timezone

from group import PIS, SCREENS, Group


def clock(minutes):
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"


class Play(Group):
    def test_sync(self):
        """All screens reach the same position, stay there, and return to it after a Pi was off."""
        def worst():
            return max(abs(s["error"]) if s["error"] is not None else 9 for s in self.all_screens())
        self.wait_for(lambda: worst() < 0.05, "screens in sync")
        for name, index in SCREENS:
            status, picture = self.get("pi-master", f"/api/preview?node={name}&index={index}")
            self.assertEqual((status, picture[:2]), (200, b"\xff\xd8"), name)
        self.assertEqual(self.get("pi-master", "/api/preview?node=nope&index=0")[0], 404)
        self.restart("pi-3")
        self.wait_for(lambda: len(self.online()) == 3 and self.screen("pi-3")["message"] == "playing" and worst() < 0.05,
                      "pi-3 in sync again")

    def test_files(self):
        """Uploads, playlists with photos, the backup copy, deleting, and export and import."""
        self.assertEqual(self.upload("junk.mp4", b"hello"), 400)
        self.add_video("a.mp4", 4)
        self.add_video("b.mp4", 4)
        self.add_photo("c.jpg")
        playlist = self.add_playlist("Mix", ("a.mp4", 0), ("c.jpg", 3))
        self.refused("pi-master", "assign", {"node": "pi-2", "index": 0, "file": "playlist:zz"})
        self.assign("pi-2", 0, "playlist:" + playlist)
        self.assign("pi-3", 0, "c.jpg")
        self.do("pi-master", "pi", {"node": "pi-3", "label": "Window", "off": [], "rotate": [90, 0]})
        self.wait_for(lambda: self.screen("pi-2")["items"] == 2 and self.screen("pi-3")["file"] == "c.jpg", "new choices")
        self.wait_for(lambda: self.screen("pi-2")["message"] == "playing", "playlist")
        backup = self.overview()["backup"]
        self.wait_for(lambda: self.overview()["nodes"][backup]["backup"] == [4, 4], "a full backup")

        status, saved = self.get("pi-master", "/api/export")
        self.assertEqual(status, 200)
        self.assertFalse({"key", "auth"} & set(saved))
        self.do("pi-master", "playlist-delete", {"id": playlist})
        self.do("pi-master", "delete", {"name": "b.mp4"})
        self.wait_for(lambda: len(self.run_on(backup, "ls", "/data/cache").split()) == 3, "the copy to be deleted too")
        for wrong in ({"pisync": 2}, {"schedule": [{"days": [9]}]}, {"timezone": "No/Where"}, {"playlists": [1]}):
            self.refused("pi-master", "import", {**copy.deepcopy(saved), **wrong})
        self.do("pi-master", "import", saved)
        again = self.get("pi-master", "/api/export")[1]
        self.assertEqual({**again, "exported": 0}, {**saved, "exported": 0})
        self.wait_for(lambda: self.screen("pi-2")["items"] == 2, "the imported playlist")

    def test_schedule(self):
        """Rules act on the screens they are for, in the chosen time zone."""
        self.add_video("a.mp4", 4)
        self.refused("pi-master", "settings", {"hwdec": "no", "backup": "", "timezone": "Mars/Base"})
        self.settings(timezone="Asia/Kolkata")
        now = datetime.now(timezone.utc)
        shown = datetime.fromisoformat(self.overview()["clock"]["time"]).replace(tzinfo=timezone.utc)
        self.assertAlmostEqual((shown - now).total_seconds() / 60, 330, delta=1.5)

        there = now.hour * 60 + now.minute + 330

        def rule(play, node):
            return {"days": list(range(7)), "from": clock(there - 10), "to": clock(there + 30), "play": play, "screens": [[node, 0]]}
        self.refused("pi-master", "schedule", {"rules": [{**rule("off", "pi-3"), "from": "9:00"}]})
        self.do("pi-master", "schedule", {"rules": [rule("off", "pi-3"), rule("a.mp4", "pi-2")]})
        self.wait_for(lambda: self.screen("pi-3")["message"] == "off, as scheduled" and self.screen("pi-2")["file"] == "a.mp4",
                      "the schedule to act")
        self.assertEqual(self.screen("pi-master")["file"], "pisync-test.mp4")
        self.settings(timezone="UTC")
        self.wait_for(lambda: self.screen("pi-3")["message"] == "playing" and self.screen("pi-2")["file"] == "pisync-test.mp4",
                      "the rules to end in another time zone")

    def test_wait_for_longest(self):
        """With waiting on, a short video holds until the longest one ends, then all start together."""
        self.add_video("short.mp4", 4)
        self.add_video("long.mp4", 12)
        for name, index in SCREENS:
            self.assign(name, index, "long.mp4" if name == "pi-3" else "short.mp4")
        self.wait_for(lambda: self.screen("pi-3")["file"] == "long.mp4", "the new videos")
        for mode in ("freeze", "black"):
            self.settings(wait=mode)
            for message in ("waiting", "playing", "waiting"):
                self.wait_for(lambda: all(self.screen(n, i)["message"] == message for n, i in SCREENS[:3]),
                              f"{message} with {mode}")
                self.assertEqual(self.screen("pi-3")["message"], "playing")
        self.settings(wait="")
        self.wait_for(lambda: all(s["message"] == "playing" for s in self.all_screens()), "waiting to end")
        for _ in range(28):     # longer than the longest video
            self.assertNotIn("waiting", [s["message"] for s in self.all_screens()])
            time.sleep(0.5)
        self.assertEqual(self.online(), sorted(PIS))
