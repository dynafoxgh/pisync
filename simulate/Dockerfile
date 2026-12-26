# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
# Simulates three Pis with four screens on a PC. See "Try it on your PC" in the README.
FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    mpv ffmpeg python3 qrencode fonts-dejavu-core xvfb x11vnc novnc websockify hostname tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY pisync.py index.html pisync-test.mp4 /app/
COPY simulate/mpv simulate/start.sh /sim/
RUN chmod +x /sim/mpv /sim/start.sh
ENTRYPOINT ["/sim/start.sh"]
