#!/bin/bash
# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
# start.sh screens                      shows the simulated screens in the browser
# start.sh <role> <master> <ports>      runs one Pi
export DISPLAY=:1 PATH="/sim:$PATH"

if [ "$1" = screens ]; then
  rm -f /tmp/.X1-lock /tmp/.X11-unix/X1
  Xvfb :1 -screen 0 1284x724x24 -nolisten tcp -ac &
  until [ -e /tmp/.X11-unix/X1 ]; do sleep 0.2; done
  x11vnc -display :1 -localhost -forever -shared -nopw -nocursor -noshm -quiet >/dev/null 2>&1 &
  exec websockify --web /usr/share/novnc 6080 localhost:5900 >/dev/null 2>&1
fi

# Only the first time, so a role changed on the web page is kept.
if [ ! -e /data/config.json ]; then
  printf '{"role": "%s", "master": "%s", "name": "%s", "outputs": %s}\n' "$1" "$2" "$(hostname)" "$3" > /data/config.json
  if [ "$1" = master ]; then
    mkdir -p /data/media
    cp /app/pisync-test.mp4 /data/media/
  fi
fi
while true; do
  python3 -u /app/pisync.py /data/config.json
  sleep 2
done
