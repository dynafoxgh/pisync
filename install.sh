#!/bin/bash
# Run as your normal user on Raspberry Pi OS Lite (64-bit):
#   bash install.sh master
#   bash install.sh slave pi-master.local
set -euo pipefail

role="${1:-}"
master="${2:-127.0.0.1}"
if [[ "$role" != master && "$role" != slave ]] || [[ "$role" == slave && $# -lt 2 ]]; then
  echo "Usage: bash install.sh master   OR   bash install.sh slave <master-name>.local"
  exit 1
fi
if [[ $EUID -eq 0 ]]; then
  echo "Run this as your normal user, without sudo."
  exit 1
fi

here="$(cd "$(dirname "$0")" && pwd)"
app="$HOME/pisync-app"
data="$HOME/pisync-data"

sudo apt-get update
sudo apt-get install -y mpv labwc ffmpeg python3

mkdir -p "$app" "$data"
if [[ "$here" != "$app" ]]; then
  cp "$here/pisync.py" "$here/index.html" "$app/"
fi
printf '{"role": "%s", "master": "%s", "name": "%s"}\n' "$role" "$master" "$(hostname)" > "$data/config.json"

cat > "$app/start.sh" <<'EOF'
#!/bin/bash
# Started by labwc. Restarts pisync if it ever stops.
while true; do
  pkill -f 'input-ipc-server=.*pisync-data' || true
  python3 "$HOME/pisync-app/pisync.py" 2>&1 | logger -t pisync
  sleep 2
done
EOF
chmod +x "$app/start.sh"

# An invisible mouse pointer, so none shows on top of the videos.
mkdir -p "$HOME/.icons/pisync-blank/cursors"
python3 - "$HOME/.icons/pisync-blank/cursors" <<'EOF'
import struct, sys
data = b"Xcur" + struct.pack("<15I", 16, 0x10000, 1, 0xfffd0002, 24, 28,
                             36, 0xfffd0002, 24, 1, 1, 1, 0, 0, 0) + bytes(4)
for name in ("default", "left_ptr"):
    open(f"{sys.argv[1]}/{name}", "wb").write(data)
EOF

# Log in on the first console at boot, and start the screens from there.
sudo raspi-config nonint do_boot_behaviour B2
touch "$HOME/.bash_profile"
if ! grep -q pisync-app "$HOME/.bash_profile"; then
  cat >> "$HOME/.bash_profile" <<'EOF'
[ -f ~/.profile ] && . ~/.profile
if [ "$(tty)" = /dev/tty1 ]; then
  export XCURSOR_THEME=pisync-blank XCURSOR_SIZE=24
  exec labwc -s "$HOME/pisync-app/start.sh"
fi
EOF
fi

echo "Done. Reboot with: sudo reboot"
[[ "$role" == master ]] && echo "Then open http://$(hostname).local:8080" || true
