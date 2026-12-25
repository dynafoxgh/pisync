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

[Convert your videos](#convert-videos), upload them there and pick one for each screen. The Pis start by themselves after a power cut.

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

## Good to know

- The web page has no password. Keep it on a network you trust and don't open it to the internet.
- If the master is off, the slaves keep playing and slowly drift. They line up again when it returns.
- Logs: `journalctl -t pisync -f`
- To update, copy the new folder to each Pi, run `install.sh` again and reboot.
