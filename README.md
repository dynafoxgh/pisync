# pisync

Plays a different video on every screen, in sync, on several Raspberry Pis with one or two screens each.
You manage everything on the master's web page. The slaves copy their videos and settings from it.

## Install

1. With Raspberry Pi Imager, put **Raspberry Pi OS Lite (64-bit)** on each card. Give each Pi its own
   hostname (`pi-master`, `pi-2`, `pi-3`), use the same username, and turn on SSH.
2. Connect all three Pis to the same network with cables, and connect one or two screens to each.
3. Copy this folder to every Pi: `scp -r pisync <user>@pi-master.local:` (same for `pi-2` and `pi-3`).
4. On the master: `bash pisync/install.sh master`
5. On both slaves: `bash pisync/install.sh slave pi-master.local`
6. Reboot all three, then open http://pi-master.local:8080

A new install plays a test video with a counter on every connected screen, so you can check right away that they
run in sync. Delete it on the web page when you're done, or Pis you add later will start with it too.

[Convert your videos](#convert-videos), upload them there and pick one for each screen. The Pis start by themselves after a power cut.

## Find the web page

When a Pi starts, each screen shows a QR code and the address of the web page for 30 seconds, for example
`http://192.168.1.20:8080`. Scan it with a phone on the same network. Every Pi shows the master's page, because
you manage all of them there. Below it are the Pi's own name, role and IP address.

A screen you plug in later shows it too, the first time. If a slave can't find the master, the code opens the
slave's own page instead, where you can [change that](#change-the-master).
To change the time, add `"info_seconds": 10` to `~/pisync-data/config.json` (0 turns it off) and reboot.

## Change the master

- **Make another Pi the master**: on the dashboard, click **Edit** on that Pi and then **Make this Pi the master**. It copies
  all videos and settings first. Then the old master becomes a slave, and the other Pis follow by themselves, also when
  they were off. The dashboard moves to the new master's address.
- **Turn a master into a slave**, or connect a new Pi: on the dashboard of the master you keep, click **Add a Pi** and
  enter its name or IP address. Its own videos stay on it, but are no longer used.
- **The master is broken**: open `http://<ip of a slave>:8080` and click **Make this Pi the master**. It keeps the settings and
  its own videos. Upload the other videos again under the same names, and bring over the other Pis with **Add a Pi**.

Every slave has such a page. There you can also let it follow another master.
All Pis need the same version of pisync for this.

## Settings

Everything is on the web page, and changes apply right away:

- **Screens**: pisync finds the connected screens by itself, also when you plug one in later. A port
  without a screen is skipped. To leave a connected screen unused, click **Edit** on that Pi and untick its port.
- **Names**: **Edit** also lets you give each Pi a clear name, such as "Front window".
- **Video decoding**: under **Settings**. Try another option if videos stutter or stay black.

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

The addresses in the QR code and in links to other Pis only work inside Docker, so use the ones above.

## Good to know

- The web page has no password. Keep it on a network you trust and don't open it to the internet.
- If the master is off, the slaves keep playing and slowly drift. They line up again when it returns.
- Logs: `journalctl -t pisync -f`
- To update, copy the new folder to each Pi, run `bash pisync/install.sh` without anything behind it, and reboot. This keeps its role and settings.
