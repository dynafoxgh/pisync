<img src="docs/icon.svg" alt="" width="80">

# pisync

[![Raspberry Pi](https://img.shields.io/badge/Raspberry%20Pi-A22846?logo=raspberrypi&logoColor=white)](#install)
[![Release](https://img.shields.io/github/v/release/dynafoxgh/pisync?include_prereleases)](https://github.com/dynafoxgh/pisync/releases)
[![License](https://img.shields.io/github/license/dynafoxgh/pisync)](LICENSE)

Plays a different video on every screen, in sync, on several Raspberry Pis with one or two screens each.
You manage everything on the master's web page. The slaves copy their videos and settings from it.

![The dashboard, with a live preview of every screen](docs/dashboard.png)

Four screens on three Pis, all in sync:

![Four screens, each with its own video or photo](docs/screens.jpg)

## Install

1. With Raspberry Pi Imager, put **Raspberry Pi OS Lite (64-bit)** on each card. Give each Pi its own
   hostname (`pi-master`, `pi-2`, `pi-3`), use the same username, and turn on SSH.
2. Connect all three Pis to the same network with cables, and connect one or two screens to each.
3. On the master, over SSH:

       curl -fsSL https://raw.githubusercontent.com/dynafoxgh/pisync/main/install.sh | bash -s -- master

4. On both slaves:

       curl -fsSL https://raw.githubusercontent.com/dynafoxgh/pisync/main/install.sh | bash -s -- slave pi-master.local

5. Reboot all three with `sudo reboot`, then open http://pi-master.local:8080

This installs the newest [release](https://github.com/dynafoxgh/pisync/releases).
You can also copy this folder to each Pi and run `bash pisync/install.sh master` or
`bash pisync/install.sh slave pi-master.local` there.

Tested on a Raspberry Pi 4 Model B (8 GB) with Raspberry Pi OS Lite (Trixie).

A new install plays a test video with a counter on every connected screen, so you can check right away that they
run in sync. Delete it on the web page when you're done, or Pis you add later will start with it too.

[Convert your videos](#convert-videos), upload them there and pick one for each screen. The Pis start by themselves after a power cut.

## Find the web page

<img src="docs/startup.png" alt="A screen at startup, with a QR code and the address of the web page" width="480">

When a Pi starts, each screen shows a QR code and the address of the web page for 30 seconds, for example
`http://192.168.1.20:8080`. Scan it with a phone on the same network. Every Pi shows the master's page, because
you manage all of them there. Below it are the Pi's own name, role and IP address.

A screen you plug in later shows it too, the first time. If a slave can't find the master, the code opens the
slave's own page instead, where you can [change that](#change-the-master).
To change the time, add `"info_seconds": 10` to `~/pisync-data/config.json` (0 turns it off) and reboot.

## Change the master

- **Make another Pi the master**: on the dashboard, click **Manage** on that Pi and then **Make this Pi the master**. It copies
  all videos and settings first. Then the old master becomes a slave, and the other Pis follow by themselves, also when
  they were off. The dashboard moves to the new master's address.
- **Let a Pi run on its own**: click **Manage** on that Pi and then **Run on its own**. It leaves the group and becomes a
  separate master with its own dashboard. It keeps its screens, videos, schedule and password, and the other Pis stay as
  they are. This also works on the Pi's own page, `http://<its ip>:8080`, for example when the master is off.
- **Turn a master into a slave**, or connect a new Pi: on the dashboard of the master you keep, click **Add a Pi** and
  enter its name or IP address. Its own videos stay on it, but are no longer used.
- **The master is broken**: open `http://<ip of a slave>:8080` and click **Make this Pi the master**, then bring over the other
  Pis with **Add a Pi**. Use the backup Pi for this, as it has all videos. **Settings** on the dashboard shows which one
  that is. Another slave only has the videos it plays itself.
  Do this before you install a new master. After that, connect the repaired Pi with **Add a Pi**.

Every slave has such a page. There you can also let it follow another master.
All Pis need the same version of pisync for this.

## Settings

Everything is on the web page, and changes apply right away:

- **Screens**: pisync finds the connected screens by itself, also when you plug one in later. A port
  without a screen is skipped. To leave a connected screen unused, click **Manage** on that Pi and untick its port.
- **Names**: **Manage** also lets you give each Pi a clear name, such as "Front window".
- **Turned screens**: for a screen that hangs upright, choose under **Manage** how it was turned.
- **Previews**: every few seconds a small picture of what each screen plays. **Hide previews** turns them off in your
  browser. The Pis only make them while someone has the dashboard open.
- **Export and import**: under **Settings** you can save the screens, playlists, schedule and names in a file, and go back
  to it later. Videos and the password are not in it. Videos that are gone play again once you upload them under the same name.
- **Identify** shows on each screen which Pi and port it is, with the QR code. A screen that the schedule turned off
  comes on for this, and also for the QR code at startup, and then goes off again.
- **Backup**: one slave keeps a copy of all videos, by default the first one that connects. Change it under **Settings**.
- **Health**: under each Pi you see its temperature and free space, and a warning if it gets too little power or too hot.
- **Reboot and shut down**: under **Manage**. You can also reboot all Pis together under **Settings**. A Pi that is shut down only starts again
  when you unplug it and plug it back in.
- **Automatic reboot**: under **Settings**, choose the days and the time at which all Pis reboot, such as every night at
  04:00. The screens are black for about a minute, and don't show the QR code after it. A Pi that is off at
  that time skips it.
- **Video decoding**: under **Settings**. Try another option if videos stutter or stay black.

## Playlists, photos and schedule

![Playlists and the schedule on the dashboard](docs/schedule.png)

- **Playlist**: several videos and photos in a row. Pick it for a screen like a video. Screens with the same playlist, or
  with playlists of the same total length, stay in sync. Expect a very short hitch when one video changes to the next.
- **Different lengths**: normally each screen repeats its own video, so they no longer start at the same moment. Under
  **Settings** you can let shorter ones wait on their last frame or on black, until the longest one on any screen ends.
- **Photos**: JPG, PNG or WebP. In a playlist you choose how many seconds each one shows.
- **Schedule**: plays something else, or turns screens off, on the days and times you choose. If rules overlap, the upper
  one counts. All Pis use the master's clock, in the time zone you pick under **Settings**, such as Europe/Brussels.
  A Pi has no clock battery: without internet the time is wrong after a power cut, unless you add one (the Pi 5 has a
  connector for it). The dashboard warns you about this.

## Password

Without a password, anyone on the network can change everything, and could even set a password and take over.
Set one under **Settings**. It then works on every Pi, and a new slave has to be approved on the dashboard.
The first time, you also choose which connected Pis to keep. Untick any you don't know.

- **Forgot it?** Run `python3 ~/pisync-app/pisync.py reset-password` on the master and reboot it.
- The page uses plain HTTP, so someone who can listen in on the network could still read the password.
  Don't use one that you use elsewhere.

## Update

With a password set, you can update all Pis from **Settings**: choose the **Source code (zip)** of the newest
[release](https://github.com/dynafoxgh/pisync/releases). The master installs it, and the slaves follow, also those that were off.
If the new version keeps crashing on a Pi, that Pi goes back to the previous one.

This replaces the program itself. If a new version needs a new `install.sh`, or without a password, run this on each Pi
and reboot. It keeps the role and settings:

    curl -fsSL https://raw.githubusercontent.com/dynafoxgh/pisync/main/install.sh | bash

To try the newest code before it is released, end the command with this instead of `| bash`:

    | PISYNC_URL=https://github.com/dynafoxgh/pisync/archive/refs/heads/main.tar.gz bash

To see which [release](https://github.com/dynafoxgh/pisync/releases) a Pi has, run `python3 ~/pisync-app/pisync.py --version`.
The code behind it also changes between releases.

## Convert videos

All videos should be H.264, 1080p, 30 fps or lower, and exactly the same length. `pisync_convert.py` does
this for you on your PC (Windows, Mac or Linux). It also removes the sound and never changes your originals.

It needs Python 3.9 or newer and ffmpeg:

- Windows: `winget install Gyan.FFmpeg`
- Mac: `brew install ffmpeg`
- Linux: `sudo apt install ffmpeg python3-tk`

To open the window, where you add videos, choose the options and click Convert:

    python pisync_convert.py

Or use the command line:

    python pisync_convert.py a.mov b.mp4 --length shortest --send pi-master.local

| Option | What it does |
| --- | --- |
| `--length` | `shortest` (default), `longest` or a number of seconds. Longer videos are cut, shorter ones repeat. |
| `--fit` | For videos that are not 16:9: `bars` (default) adds black bars, `crop` fills the screen and cuts the edges. |
| `--out` | Folder for the results. Default: `pisync-converted` in the current folder. |
| `--send` | Also uploads the results to the master, for example `pi-master.local`. |
| `--password` | Asks for the password of the web page, if it has one. |

Convert all videos that play together in one go, so they get the same length.

To convert one by hand with ffmpeg instead, use the same `-t` (length in seconds) for every video:

    ffmpeg -i in.mov -an -vf "scale=1920:1080,fps=30" -t 60 -c:v libx264 -preset slow -b:v 10M -maxrate 12M -bufsize 20M -pix_fmt yuv420p -g 30 out.mp4

## Try it on your PC

With Docker you can simulate a master with two screens and two slaves with one each. Run this in this folder:

    docker compose -f simulate/compose.yaml up --build

- The four screens: http://localhost:6080/vnc_lite.html?scale=true
- The dashboard of pi-master: http://localhost:8080
- The pages of pi-2 and pi-3: http://localhost:8082 and http://localhost:8083

Ctrl+C stops it. Your videos and settings are kept; the same command with `down -v` instead of `up --build` clears them.
To see what happens when one Pi loses power, use `stop pi-master` and `start pi-master` there.

Turning screens, health and rebooting only work on a real Pi. The addresses in the QR code and in links to other Pis only work inside Docker, so use the ones above.

## Tests

The tests start three simulated Pis for each check, and run the installer in a container. They need Docker and Python:

    python3 -m unittest discover -s tests -v

GitHub runs them after every push. They leave a running simulator alone.

## Good to know

- Set a [password](#password), and don't open the web page to the internet.
- If the master is off, the slaves keep playing and slowly drift. They line up again when it returns.
- Logs: `journalctl -t pisync -f`

## License

Copyright (C) 2026 Dynexs. pisync is free software under the [GNU Affero General Public License, version 3](LICENSE) (AGPL-3.0-only). It comes without any warranty.

You may use, change and share it, also commercially. If you share it, or let others use your changed version over a network, you must offer them its source code under the same license.
If you run a changed version, point the "Source code" link at the bottom of `index.html` to your own source.
