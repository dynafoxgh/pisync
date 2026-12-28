#!/bin/bash
# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
# Run as your normal user on Raspberry Pi OS Lite (64-bit):
#   bash install.sh master
#   bash install.sh slave pi-master.local
#   bash install.sh          (updates, and keeps the role and settings)
# Without the rest of pisync next to it, it downloads the newest release first. So this works too:
#   curl -fsSL https://raw.githubusercontent.com/dynafoxgh/pisync/main/install.sh | bash -s -- master
# To install something else, such as the newest code, put its address in PISYNC_URL. See the README.
set -euo pipefail

# Colours and a spinner, but only for a person who is watching.
bold="" green="" red="" grey="" off="" watched=""
if [[ -t 1 && "${TERM:-dumb}" != dumb ]]; then
  watched=yes
  if [[ -z "${NO_COLOR:-}" ]]; then
    bold=$'\e[1m' green=$'\e[32m' red=$'\e[31m' grey=$'\e[90m' off=$'\e[0m'
  fi
fi
tmp="" spinner=""
clean_up() {
  if [[ -n "$spinner" ]]; then kill "$spinner" 2>/dev/null || true; fi
  if [[ -n "$tmp" ]]; then rm -rf "$tmp"; fi
}
trap clean_up EXIT

done_with() { echo "  ${green}[ok]${off} $1"; }
failed() { echo "  ${red}[failed]${off} $1"; }

spin() {      # stops by itself if the installer is gone
  while kill -0 $$ 2>/dev/null; do
    for c in '|' '/' '-' '\'; do
      printf '\r  %s[%s]%s  %s' "$grey" "$c" "$off" "$1"
      sleep 0.2
    done
  done
}

# step <text> <command>: runs it, and shows what it said only if it fails.
step() {
  local text="$1" code=0
  shift
  if [[ -n "$watched" ]]; then
    spin "$text" &
    spinner=$!
  fi
  "$@" > "$tmp/log" 2>&1 </dev/null || code=$?
  if [[ -n "$spinner" ]]; then
    kill "$spinner" 2>/dev/null || true
    wait "$spinner" 2>/dev/null || true
    spinner=""
    printf '\r\e[K'
  fi
  if [[ $code -ne 0 ]]; then
    failed "$text"
    tail -n 20 "$tmp/log" | sed 's/^/       /'
    exit "$code"
  fi
  done_with "$text"
}

role="${1:-}"
master="${2:-127.0.0.1}"
config="$HOME/pisync-data/config.json"
if [[ -z "$role" && -e "$config" ]]; then
  role="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["role"])' "$config")"
  master="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["master"])' "$config")"
elif [[ "$role" != master && "$role" != slave ]] || [[ "$role" == slave && $# -lt 2 ]]; then
  echo "Usage: bash install.sh master   OR   bash install.sh slave <master-name>.local"
  echo "To update an installed Pi: bash install.sh"
  exit 1
fi
if [[ $EUID -eq 0 ]]; then
  echo "Run this as your normal user, without sudo."
  exit 1
fi

tmp="$(mktemp -d)"
if [[ -z "${PISYNC_STARTED:-}" ]]; then     # not again by the installer in the download
  echo
  echo "  ${bold}pisync${off} ${grey}- synced video on every screen${off}"
  echo
fi

self="${BASH_SOURCE[0]:-}"      # empty when it comes from curl
if [[ -z "$self" || ! -e "$(dirname "$self")/pisync.py" ]]; then
  url="${PISYNC_URL:-}"
  if [[ -z "$url" ]]; then
    # The list, as the "latest" of GitHub leaves out pre-releases. The newest comes first.
    if ! curl -fsSL "${PISYNC_RELEASES:-https://api.github.com/repos/dynafoxgh/pisync/releases?per_page=1}" -o "$tmp/releases.json" ||
       ! found="$(python3 -c 'import json, sys; r = json.load(open(sys.argv[1]))[0]; print(r["tag_name"], r["tarball_url"])' "$tmp/releases.json" 2>/dev/null)"; then
      failed "Could not find the newest release on GitHub. Check the internet connection, or try again in an hour."
      exit 1
    fi
    done_with "The newest release is ${found%% *}"
    url="${found#* }"
  fi
  step "Download pisync" curl -fsSL "$url" -o "$tmp/pisync.tar.gz"
  step "Unpack it" tar -xzf "$tmp/pisync.tar.gz" -C "$tmp" --strip-components=1
  [[ -e "$tmp/pisync.py" ]] || { failed "The download has no pisync.py in it."; exit 1; }
  PISYNC_STARTED=yes bash "$tmp/install.sh" "$@" </dev/null
  exit
fi

here="$(cd "$(dirname "$self")" && pwd)"
app="$HOME/pisync-app"
data="$HOME/pisync-data"

sudo true       # asks for the password now, if it needs one, and not behind the spinner
step "Look for new packages" sudo env DEBIAN_FRONTEND=noninteractive apt-get update
step "Install the programs it needs (can take a few minutes)" sudo env DEBIAN_FRONTEND=noninteractive \
  apt-get install -y mpv labwc ffmpeg python3 qrencode fonts-dejavu-core wlr-randr tzdata

mkdir -p "$app" "$data"
if [[ "$here" != "$app" ]]; then
  cp "$here/pisync.py" "$here/index.html" "$app/"
fi
version="$(python3 "$app/pisync.py" --version 2>/dev/null | cut -d' ' -f1 || true)"
done_with "Copy pisync${version:+ $version} to $app"
# Leftovers of an update on the web page, which this install replaces.
for old in pisync.py.bad pisync.py.old index.html.old; do
  rm -f "$HOME/pisync-app/$old"
done
rm -f "$HOME/pisync-data/updated.json"
# A new master starts with a test video. It doesn't come back after you delete it.
if [[ "$role" == master && -e "$here/pisync-test.mp4" && ! -e "$data/settings.json" && -z "$(ls "$data/media" 2>/dev/null)" ]]; then
  mkdir -p "$data/media"
  cp "$here/pisync-test.mp4" "$data/media/"
fi
python3 - "$config" "$role" "$master" "$(hostname)" <<'EOF'
import json, os, sys
os.umask(0o077)     # it holds the key that the Pis use between them
path, role, master, name = sys.argv[1:]
config = json.load(open(path)) if os.path.exists(path) else {}
config.update(role=role, master=master, name=name)
with open(path + ".tmp", "w") as f:
    json.dump(config, f, indent=2)
os.replace(path + ".tmp", path)
EOF
done_with "Save the settings of this Pi"

cat > "$app/start.sh" <<'EOF'
#!/bin/bash
# Started by labwc. Restarts pisync if it ever stops.
cd "$HOME/pisync-app"
crashes=0
while true; do
  pkill -f 'input-ipc-server=.*pisync-data' || true
  started=$SECONDS
  python3 pisync.py 2>&1 | logger -t pisync
  if [[ ${PIPESTATUS[0]} -ne 0 && $((SECONDS - started)) -lt 60 ]]; then
    crashes=$((crashes + 1))
  else
    crashes=0
  fi
  # An update from the web page that keeps crashing: go back to the version before it.
  if [[ $crashes -ge 3 && -e pisync.py.old ]]; then
    logger -t pisync "the update keeps crashing, going back"
    mv pisync.py pisync.py.bad
    mv pisync.py.old pisync.py
    mv index.html.old index.html
    crashes=0
  fi
  sleep 2
done
EOF
chmod +x "$app/start.sh"

# Lets the web page reboot and shut down this Pi, and nothing else.
echo "$USER ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff" > "$data/sudoers"
sudo visudo -cqf "$data/sudoers"
sudo install -m 440 -o root -g root "$data/sudoers" /etc/sudoers.d/pisync
rm "$data/sudoers"
done_with "Let the web page reboot and shut down this Pi"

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
step "Start pisync when the Pi starts" sudo raspi-config nonint do_boot_behaviour B2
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

echo
if [[ "$role" == master ]]; then
  echo "  ${green}${bold}Done.${off} $(hostname) is a master."
else
  echo "  ${green}${bold}Done.${off} $(hostname) is a slave of $master."
fi
echo
echo "  Now reboot:    ${bold}sudo reboot${off}"
if [[ "$role" == master ]]; then
  echo "  Then open:     ${bold}http://$(hostname).local:8080${off}"
else
  echo "  Then scan the QR code on its screen, or open the web page of the master."
fi
echo
