# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
"""Runs the real installer in a container, with only raspi-config replaced."""
import subprocess
import unittest

from group import ROOT, build

SETUP = r"""
set -e
apt-get update -qq
apt-get install -y -qq sudo curl procps >/dev/null 2>&1
useradd -m -s /bin/bash pi
echo 'pi ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/test
printf '#!/bin/sh\necho "$@" >> /tmp/raspi-config.log\n' > /usr/bin/raspi-config
chmod +x /usr/bin/raspi-config
# The same shape as a download from GitHub.
tar -czf /tmp/download.tar.gz -C /repo --transform 's,^,pisync-main/,' install.sh pisync.py index.html pisync-test.mp4
cp /check.sh /home/pi/check.sh
exec su - pi -c 'bash -e check.sh'
"""

CHECK = r"""
export PISYNC_RELEASES=file:///tmp/releases.json     # the same shape as the answer of GitHub
echo '[{"tag_name": "v9.9.9", "tarball_url": "file:///tmp/download.tar.gz"}, {"tag_name": "v1.0.0", "tarball_url": "file:///old"}]' > /tmp/releases.json
echo '[]' > /tmp/none.json
ok() { echo "ok: $1"; }
is() { [ "$2" = "$3" ] || { echo "FAILED: $1: '$2' is not '$3'"; exit 1; }; ok "$1"; }
value() { python3 -c 'import json, sys; print(json.load(open("pisync-data/config.json")).get(sys.argv[1]))' "$1"; }
piped() { cat /repo/install.sh | bash -s -- "$@"; }

if piped; then echo "FAILED: no role on a new Pi"; exit 1; fi
if piped slave; then echo "FAILED: a slave without a master"; exit 1; fi
if PISYNC_URL=file:///nothing piped master; then echo "FAILED: no download"; exit 1; fi
for wrong in none.json missing.json; do
  if PISYNC_RELEASES=file:///tmp/$wrong piped master > /tmp/output; then echo "FAILED: no release"; exit 1; fi
  is "says so with $wrong" "$(grep -c 'Could not find the newest release' /tmp/output)" 1
done
is "nothing installed by those" "$(ls -d pisync-* 2>/dev/null)" ""

piped slave pi-master.local
is "slave" "$(value role) $(value master)" "slave pi-master.local"
cmp /repo/pisync.py pisync-app/pisync.py
cmp /repo/index.html pisync-app/index.html
is "version" "$(python3 pisync-app/pisync.py --version | sed -E 's/^[0-9]+\.[0-9]+\.[0-9]+ \([0-9a-f]{8}\)$/fine/')" fine
is "no test video on a slave" "$(ls pisync-data/media 2>/dev/null)" ""
is "nothing left in /tmp" "$(ls -d /tmp/tmp.* 2>/dev/null)" ""
is "sudo rule" "$(sudo stat -c '%a %U' /etc/sudoers.d/pisync)" "440 root"
is "starts at boot" "$(cat /tmp/raspi-config.log)" "nonint do_boot_behaviour B2"
command -v mpv labwc wlr-randr qrencode ffmpeg >/dev/null && ok "programs"

python3 -c 'import json; p = "pisync-data/config.json"; c = json.load(open(p)); c["info_seconds"] = 10; json.dump(c, open(p, "w"))'
echo old > pisync-app/pisync.py
PISYNC_RELEASES=file:///nothing PISYNC_URL=file:///tmp/download.tar.gz piped
is "an update keeps the settings" "$(value role) $(value master) $(value info_seconds)" "slave pi-master.local 10"
cmp /repo/pisync.py pisync-app/pisync.py
is "config is private" "$(stat -c %a pisync-data/config.json)" 600
is "one start line" "$(grep -c 'exec labwc' .bash_profile)" 1

mkdir copy && tar -xzf /tmp/download.tar.gz -C copy
PISYNC_RELEASES=file:///nothing bash copy/pisync-main/install.sh master
is "master, from a folder" "$(value role)" master
is "test video" "$(ls pisync-data/media)" pisync-test.mp4

# An update that keeps crashing goes back to the version before it.
cd pisync-app
echo 'import time; time.sleep(60)' > pisync.py.old
echo 'old page' > index.html.old
echo 'raise SystemExit(1)' > pisync.py
timeout 15 ./start.sh || true
is "back to the old version" "$(cat pisync.py index.html)" "$(printf 'import time; time.sleep(60)\nold page')"
echo ALL GOOD
"""


class Install(unittest.TestCase):
    def test_install(self):
        build()
        r = subprocess.run(["docker", "run", "--rm", "-i", "-v", f"{ROOT}:/repo:ro", "--entrypoint", "bash", "pisync-test", "-c",
                            "cat > /check.sh; " + SETUP], input=CHECK.encode(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = r.stdout.decode(errors="replace")
        self.assertTrue(r.returncode == 0 and "ALL GOOD" in output, output[-6000:])
