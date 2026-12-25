# pisync

Plays a different video on every screen, in sync, on several Raspberry Pis with two screens each.
You manage everything on the master's web page. The slaves copy their videos and settings from it.

## Install

1. With Raspberry Pi Imager, put **Raspberry Pi OS Lite (64-bit)** on each card. Give each Pi its own
   hostname (`pi-master`, `pi-2`, `pi-3`), use the same username, and turn on SSH.
2. Connect all three Pis to the same network with cables, and connect the screens.
3. Copy this folder to every Pi: `scp -r pisync <user>@pi-master.local:` (same for `pi-2` and `pi-3`).
4. On the master: `bash pisync/install.sh master`
5. On both slaves: `bash pisync/install.sh slave pi-master.local`
6. Reboot all three, then open http://pi-master.local:8080

Upload the videos there and pick one for each screen. The Pis start by themselves after a power cut.

## Video format

Use H.264, 1080p, 30 fps or lower, and give all videos exactly the same length. To convert one on a PC:

    ffmpeg -i in.mov -an -vf "scale=1920:1080,fps=30" -t 60 -c:v libx264 -preset slow -b:v 10M -maxrate 12M -bufsize 20M -pix_fmt yuv420p -g 30 out.mp4

`-t 60` is the length in seconds. Use the same value for every video.

## Good to know

- The web page has no password. Keep it on a network you trust and don't open it to the internet.
- If the master is off, the slaves keep playing and slowly drift. They line up again when it returns.
- Logs: `journalctl -t pisync -f`
- If video stutters or stays black, set `"hwdec"` in `~/pisync-data/settings.json` on the master to
  `"no"` (software decoding) and reboot the master. The slaves copy that setting.
- To update, copy the new folder to each Pi, run `install.sh` again and reboot.
