#!/usr/bin/env python3
# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
"""pisync - synced video playback on several Raspberry Pis, one or two screens each.

The same program runs on every Pi. The master also runs the dashboard, stores
the videos and is the reference clock. Slaves have a small page to change their
role. Only the Python standard library is used.

    pisync.py [config.json]     run (install.sh takes care of this)
    pisync.py --version         show the version
    pisync.py reset-password    remove a forgotten password; run it on the master
"""
import base64
import bisect
import functools
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
import zoneinfo
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_FILES = ("pisync.py", "index.html")
RELEASE = "0.9.3"   # the same as the tag on GitHub, without the v
# Differs for every change, also between releases. The Pis compare this one.
VERSION = hashlib.sha256(b"".join(
    (HERE / f).read_bytes().replace(b"\r\n", b"\n") for f in APP_FILES)).hexdigest()[:8]
if "--version" in sys.argv:
    # install_app() runs a new version from the folder "update", and wants only the code.
    sys.exit(print(VERSION if HERE.name == "update" else f"{RELEASE} ({VERSION})"))

os.umask(0o077)     # the settings hold the key that the Pis use between them
RESET_PASSWORD = "reset-password" in sys.argv
CONFIG = Path(next((a for a in sys.argv[1:] if a != "reset-password"),
                   "~/pisync-data/config.json")).expanduser()
CFG = {
    "role": "master",              # "master" or "slave"
    "master": "127.0.0.1",         # address of the master (slaves only)
    "port": 8080,
    "name": socket.gethostname(),  # must be different on every Pi
    "outputs": ["HDMI-A-1", "HDMI-A-2"],   # ports without a screen are skipped
    "mpv_args": [],                # extra mpv options for this Pi only
    "info_seconds": 30,            # how long the QR code shows at startup, 0 = never
}
CFG.update(json.loads(CONFIG.read_text()))
DATA = CONFIG.parent
MEDIA = DATA / "media"      # the master's videos
CACHE = DATA / "cache"      # a slave's copies of the videos it plays
for folder in (MEDIA, CACHE):
    folder.mkdir(parents=True, exist_ok=True)
IS_MASTER = CFG["role"] == "master"

IMAGES = (".jpg", ".jpeg", ".png", ".webp")
OFF = "off"         # what a schedule plays to turn a screen off
SPARE = 500_000_000     # bytes to leave free on the card
TEST_VIDEO = "pisync-test.mp4"    # plays on new Pis until something else is picked

HARD_SEEK = 0.5    # further off than this (seconds): jump
DEADBAND = 0.02    # closer than this: leave it alone
MAX_NUDGE = 0.05   # correct small errors by at most 5% speed


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def save_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(json.dumps(value, indent=2))
        to_card(f)
    tmp.replace(path)


def load_json(path):
    """For files we can do without: None if it is missing or damaged."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log("ignoring", path.name, repr(e))
        return None


def to_card(f):
    """Waits until a file is really on the card, so a power cut can't leave it empty."""
    f.flush()
    os.fsync(f.fileno())


def file_id(path):
    st = path.stat()
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


def ask(host, method, path, body=None, timeout=5, key=None):
    """Calls another Pi and returns its answer. The key proves that we belong together."""
    c = http.client.HTTPConnection(host, CFG["port"], timeout=timeout)
    try:
        c.request(method, path, None if body is None else json.dumps(body),
                  {"X-Pisync-Key": key} if key else {})
        r = c.getresponse()
        answer = json.loads(r.read())
        if r.status != 200:
            raise OSError(answer.get("error") or f"{host} answered {r.status}")
        return answer
    finally:
        c.close()


def find_master(hosts):
    """The first of these addresses where another Pi answers as master, or None."""
    for host in hosts:
        try:
            info = ask(host, "GET", "/api/node", timeout=3)
            if info["role"] == "master" and info["name"] != CFG["name"]:
                return host
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            pass
    return None


def clean_host(text):
    """Accepts what people type or paste, such as http://pi-2.local:8080/"""
    host = re.sub(r"^https?://", "", str(text).strip()).split("/")[0].split(":")[0]
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,253}", host):
        raise ValueError("That is not a valid name or IP address.")
    return host


def connected(output):
    """Is a screen plugged into this port? Assumes yes if the system can't tell."""
    ports = list(Path("/sys/class/drm").glob("card*-*/status"))
    if not ports:
        return True
    try:
        return any(p.read_text().strip() != "disconnected" for p in ports
                   if p.parent.name.split("-", 1)[1] == output)
    except OSError:
        return True


config_lock = threading.Lock()


def save_config(**changes):
    """Changes config.json, and the copy in memory except for the role."""
    with config_lock:
        save_json(CONFIG, {**json.loads(CONFIG.read_text()), **changes})
        CFG.update({k: v for k, v in changes.items() if k != "role"})


zone = None         # the time zone chosen on the web page, None = that of this Pi


def set_zone(name):
    global zone
    try:
        zone = zoneinfo.ZoneInfo(name) if name else None
    except (OSError, ValueError, zoneinfo.ZoneInfoNotFoundError):
        log("unknown time zone", name)
        zone = None


def system_zone():
    """The time zone that this Pi itself is set to, such as Europe/Brussels."""
    try:
        return os.readlink("/etc/localtime").split("zoneinfo/")[1]
    except (OSError, IndexError):
        return time.tzname[0]


@functools.lru_cache
def all_zones():
    return ["UTC", *sorted(z for z in zoneinfo.available_timezones()
                           if "/" in z and not z.startswith(("Etc/", "SystemV/")))]


def local_time():
    """Seconds since 1970 as shown by a clock on the wall here."""
    now = time.time()
    return now + datetime.fromtimestamp(now, zone).astimezone(zone).utcoffset().total_seconds()


def own_ip(toward=None):
    """This Pi's address on the network, or None when there is no network yet."""
    try:
        # Connecting UDP sends nothing, it only picks the network port to use.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((toward or "192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        pass
    try:    # a network without a router
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2).stdout
        return next((ip for ip in out.split() if "." in ip), None)
    except (OSError, subprocess.SubprocessError):
        return None


@functools.lru_cache(maxsize=8)
def qr_code(text):
    """Rows of a QR code, where "##" is a dark square. Empty if it can't be made."""
    try:
        return subprocess.run(["qrencode", "-t", "ASCII", "-m", "0", "-o", "-", text],
                              capture_output=True, text=True, timeout=5, check=True).stdout.splitlines()
    except (OSError, subprocess.SubprocessError) as e:
        log("cannot make the QR code:", repr(e))
        return []


def is_image(name):
    return name.lower().endswith(IMAGES)


def scheduled(rules, node, index, now):
    """What the schedule says for a screen: a video, a playlist, OFF or None.
    now is the time on the wall. The first rule that matches wins."""
    day, second = divmod(int(now), 86400)
    day, minute = (day + 3) % 7, second // 60       # 1970 began on a Thursday
    for rule in rules:
        if rule["screens"] and [node, index] not in rule["screens"]:
            continue
        start, end = (int(t[:2]) * 60 + int(t[3:]) for t in (rule["from"], rule["to"]))
        if start < end:
            active = day in rule["days"] and start <= minute < end
        else:       # past midnight, or the whole day if both are the same
            active = (day in rule["days"] and minute >= start
                      or (day - 1) % 7 in rule["days"] and minute < end)
        if active:
            return rule["play"]
    return None


# ------------------------------------------------------------- passwords ---

def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


def new_password(password):
    salt = secrets.token_hex(16)
    return {"salt": salt, "hash": hash_password(password, salt)} if password else None


guessing = threading.Lock()


def right_password(auth, password):
    """One guess at a time, and a pause after a wrong one."""
    with guessing:
        if hmac.compare_digest(hash_password(str(password), auth["salt"]), auth["hash"]):
            return True
        time.sleep(1)
        return False


def sign(auth, key, expires):
    return hmac.new((key + auth["hash"]).encode(), str(expires).encode(), "sha256").hexdigest()


def new_session(auth, key):
    expires = int(time.time()) + 30 * 86400
    return f"{expires}.{sign(auth, key, expires)}"


def valid_session(auth, key, session):
    expires, _, signature = session.partition(".")
    return (expires.isdigit() and int(expires) > time.time()
            and hmac.compare_digest(sign(auth, key, expires), signature))


def short_id(token):
    """Stands for the token of a Pi on the web page. The token itself would let others in."""
    return hashlib.sha256(token.encode()).hexdigest()[:16]


# --------------------------------------------------------------- updates ---

def read_package(source):
    """The program files from a ZIP of the pisync folder."""
    try:
        with zipfile.ZipFile(source) as z:
            names = [n for n in z.namelist() if n.split("/")[-1] == "pisync.py"]
            folder = min(names, key=len)[:-len("pisync.py")]
            infos = [z.getinfo(folder + f) for f in APP_FILES]
            if any(i.file_size > 5_000_000 for i in infos):
                raise ValueError
            return {f: z.read(i).decode() for f, i in zip(APP_FILES, infos)}
    except (zipfile.BadZipFile, ValueError, KeyError):
        raise ValueError("This is not a ZIP of pisync.") from None


def install_app(files):
    """Tries the new program, then puts it in place. Returns its version.
    start.sh goes back to the .old files if the new ones keep crashing."""
    trial = DATA / "update"
    shutil.rmtree(trial, ignore_errors=True)
    trial.mkdir()
    try:
        for f in APP_FILES:
            (trial / f).write_text(files[f], encoding="utf-8", newline="\n")
        r = subprocess.run([sys.executable, str(trial / "pisync.py"), "--version"],
                           capture_output=True, text=True, timeout=60)
        version = r.stdout.strip()
        if r.returncode or not re.fullmatch(r"[0-9a-f]{8}", version):
            raise ValueError("The new version does not start on this Pi.")
        for f in APP_FILES:
            shutil.copy(HERE / f, HERE / (f + ".old"))
            shutil.copy(trial / f, HERE / (f + ".new"))
        os.sync()       # a power cut must not leave us without a program
        for f in APP_FILES:
            (HERE / (f + ".new")).replace(HERE / f)
        (HERE / "pisync.py.bad").unlink(missing_ok=True)
        save_json(DATA / "updated.json", version)
        return version
    finally:
        shutil.rmtree(trial, ignore_errors=True)


# ---------------------------------------------------------------- health ---

def health():
    out = {"temp": None, "free": shutil.disk_usage(DATA).free, "power": None, "hot": False, "uptime": None}
    try:
        out["temp"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000)
    except (OSError, ValueError):
        pass
    try:
        out["uptime"] = int(float(Path("/proc/uptime").read_text().split()[0]))
        bits = int(subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True,
                                  timeout=5).stdout.split("=")[1], 16)
        out["power"] = "low" if bits & 1 else "was low" if bits & 0x10000 else "ok"
        out["hot"] = bool(bits & 0b1110)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return out


def clock_synced():
    """Does this Pi get the right time from the internet? None if we can't tell."""
    try:
        out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return {"yes": True, "no": False}.get(out)
    except (OSError, subprocess.SubprocessError):
        return None


def info_card(url, lines, width, height):
    """The startup screen, as drawing commands (ASS) for mpv."""
    def box(x, y, w, h, color):
        return (f"{{\\an7\\pos({x},{y})\\bord0\\shad0\\1c&H{color}&\\1a&H00&\\p1}}"
                f"m 0 0 l {w} 0 {w} {h} 0 {h}{{\\p0}}")

    def text(y, size, color, value):
        value = re.sub(r"[\\{}\n]", " ", value)
        return (f"{{\\an5\\pos({width // 2},{y})\\bord0\\shad0\\1c&H{color}&\\1a&H00&"
                f"\\fnDejaVu Sans\\fs{size}\\q2}}{value}")

    out = [box(0, 0, width, height, "120E0C")]
    top = height // 2 - 290
    rows = qr_code(url) if url else []
    if rows:
        unit = 320 // len(rows)
        size = unit * len(rows)
        x, y, edge = (width - size) // 2, top + (380 - size) // 2, 4 * unit
        out.append(box(x - edge, y - edge, size + 2 * edge, size + 2 * edge, "FFFFFF"))
        squares = [f"m {m.start() // 2 * unit} {r * unit} l {m.end() // 2 * unit} {r * unit} "
                   f"{m.end() // 2 * unit} {(r + 1) * unit} {m.start() // 2 * unit} {(r + 1) * unit}"
                   for r, row in enumerate(rows) for m in re.finditer("#+", row)]
        out.append(f"{{\\an7\\pos({x},{y})\\bord0\\shad0\\1c&H000000&\\1a&H00&\\p1}}"
                   + " ".join(squares) + "{\\p0}")
    out.append(text(top + 465, 42, "FFFFFF", lines[0]))
    out += [text(top + 520 + 38 * i, 25, "BDB2AA", line) for i, line in enumerate(lines[1:])]

    # The logo of docs/icon.svg with the name, at the bottom. Drawn in eighths of a unit (p4).
    def shape(x, y, color, points):
        path = " ".join(v if v.isalpha() else str(round(float(v) * 8 * 0.76)) for v in points.split())
        return (f"{{\\an7\\pos({x},{y})\\bord0\\shad0\\1c&H{color}&\\1a&H00&\\p4}}{path}{{\\p0}}")

    x, y = width // 2 - 62, height - 58
    out.append(shape(x, y, "FFFFFF", "m 4 0 l 23 0 23 34 4 34 b 2 34 0 32 0 30 l 0 4 b 0 2 2 0 4 0 "
                                     "m 27 0 l 46 0 b 48 0 50 2 50 4 l 50 30 b 50 32 48 34 46 34 l 27 34"))
    out.append(shape(x + 12, y + 5, "120E0C", "m 0 0 l 0 22 21 11"))
    out.append(f"{{\\an4\\pos({x + 50},{y + 13})\\bord0\\shad0\\1c&HFFFFFF&\\1a&H00&"
               f"\\fnDejaVu Sans\\fs26}}pisync")
    return "\n".join(out)


# ---------------------------------------------------------------- master ---

class Master:
    """Owns the videos, the screen assignments and the clock."""

    def __init__(self):
        self.lock = threading.RLock()
        self.path = DATA / "settings.json"
        self.settings = {"screens": {}, "pis": {}, "hwdec": "v4l2m2m-copy", "playlists": {},
                         "schedule": [], "backup": None, "auth": None, "deleted": [],
                         "timezone": "", "wait": "", "reboot": {"days": [], "time": "04:00"},
                         "key": secrets.token_hex(16)}
        if self.path.exists():
            self.settings.update(json.loads(self.path.read_text()))
        self.save()     # keeps a new key
        CFG["key"] = self.settings["key"]
        set_zone(self.settings["timezone"])
        self.epoch = 0.0
        self.nodes = {}
        self.probed = {}
        self.moving = None      # name of the Pi that is becoming the master
        self.trouble = ""       # why the last move failed
        self.waiting = {}       # Pis that want to join, by their token
        self.approved, self.refused = set(), set()
        self.commands = {}
        self.synced = None
        threading.Thread(target=self.watch_clock, daemon=True).start()

    def save(self):
        save_json(self.path, self.settings)

    def watch_clock(self):
        while True:
            self.synced = clock_synced()
            time.sleep(60)

    def files(self):
        out = {}
        for p in sorted(MEDIA.iterdir()):
            if p.name.startswith(".") or not p.is_file():
                continue
            fid = file_id(p)
            if self.probed.get(p.name, {}).get("id") != fid:
                self.probed[p.name] = {"id": fid, "size": p.stat().st_size, **probe(p, p.name)}
            out[p.name] = self.probed[p.name]
        return out

    def state(self):
        with self.lock:
            return json.loads(json.dumps(
                {**self.settings, "epoch": self.epoch, "files": self.files(), "version": VERSION}))

    def overview(self):
        with self.lock:
            now = time.monotonic()
            nodes = {n: {"online": False, "screens": []}
                     for n in [*self.settings["screens"], *self.settings["pis"]]}
            for n, v in self.nodes.items():
                nodes[n] = {**v["status"], "ip": v["ip"], "online": now - v["seen"] < 8}
            free = shutil.disk_usage(MEDIA).free
            state = self.state()
            del state["key"], state["auth"]     # not for the browser
            clock = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(local_time()))
            return {**state, "nodes": nodes, "master": CFG["name"], "free": free,
                    "moving": self.moving, "trouble": self.trouble,
                    "protected": bool(self.settings["auth"]),
                    "waiting": [{"id": short_id(t), "name": w["name"], "ip": w["ip"]}
                                for t, w in self.waiting.items() if now - w["seen"] < 8],
                    "clock": {"time": clock, "synced": self.synced,
                              "zone": self.settings["timezone"] or system_zone()}}

    def report(self, status, ip, key, token):
        """A Pi tells how it is doing, and gets everything it needs to know."""
        if ip.startswith("127."):
            ip = own_ip()
        name, now = str(status["name"]), time.monotonic()
        with self.lock:
            # Pis of another group, or with a password all unknown ones, need approval.
            if ((self.settings["auth"] or key) and token not in self.approved
                    and not hmac.compare_digest(key.encode(), self.settings["key"].encode())):
                self.waiting = {t: w for t, w in self.waiting.items() if now - w["seen"] < 60}
                if token and token not in self.refused and len(self.waiting) < 20:
                    self.waiting[token] = {"name": name[:60], "ip": ip, "seen": now}
                return {"waiting": True}
            self.waiting.pop(token, None)
            self.nodes[name] = {"seen": now, "status": status, "ip": ip, "token": token}
            self.welcome(name, status["screens"])
            if self.settings["backup"] is None and name != CFG["name"] and not self.moving:
                self.settings["backup"] = name      # the first slave keeps a copy of everything
                self.save()
            commands = [c for c in self.commands.pop(name, []) if now - c["at"] < 10]
            return {**self.state(), "commands": commands}

    def approve(self, wid, ok):
        with self.lock:
            for token in [t for t in self.waiting if short_id(t) == wid]:
                (self.approved if ok else self.refused).add(token)
                del self.waiting[token]

    def command(self, node, do):
        if do not in ("identify", "reboot", "shutdown"):
            raise ValueError("unknown command")
        with self.lock:
            now = time.monotonic()
            online = [n for n, v in self.nodes.items() if now - v["seen"] < 8]
            if node is not None and node not in online:
                raise ValueError(f"{node} is offline.")
            for n in online if node is None else [node]:
                # The master goes last, as the others get this from us.
                wait = 6 if node is None and n == CFG["name"] and do != "identify" else 0
                self.commands[n] = [{"do": do, "wait": wait, "at": now}]

    def set_password(self, current, password, keep):
        """keep: the Pis to trust with a first password, as [name, ip]. Until then anyone
        could connect, so the others have to be approved."""
        auth = self.settings["auth"]
        if auth and not right_password(auth, current):
            raise ValueError("The current password is wrong.")
        if password and len(password) < 6:
            raise ValueError("Use at least 6 characters.")
        with self.lock:
            self.settings["auth"] = new_password(password)
            # A new key locks out others who got the old one. Our Pis get it by their token.
            now = time.monotonic()
            self.approved = {v["token"] for n, v in self.nodes.items() if v["token"] and now - v["seen"] < 30
                             and (auth or [n, v["ip"]] in keep)} | {CFG.get("token")}
            CFG["key"] = self.settings["key"] = secrets.token_hex(16)
            self.save()

    def welcome(self, node, screens):
        """A Pi that was never set up gets the test video on its connected screens."""
        if self.moving or node in self.settings["screens"] or not (MEDIA / TEST_VIDEO).exists():
            return
        pair = [TEST_VIDEO if s.get("connected") else None for s in screens]
        if any(pair):
            self.settings["screens"][node] = (pair + [None, None])[:2]
            self.save()

    def check_ref(self, ref):
        """A ref is the name of a video or photo, or "playlist:<id>"."""
        kind, _, pid = ref.partition(":")
        if ref not in self.files() and not (kind == "playlist" and pid in self.settings["playlists"]):
            raise ValueError("That video or playlist does not exist.")

    def assign(self, node, index, ref):
        with self.lock:
            if ref:
                self.check_ref(ref)
            pair = self.settings["screens"].setdefault(node, [None, None])
            pair[index] = ref or None
            self.save()

    def set_playlist(self, pid, name, items):
        with self.lock:
            playlist, files = clean_playlist(name, items), self.files()
            for item in playlist["items"]:
                if item["file"] not in files:
                    raise ValueError(f"{item['file']} does not exist.")
            if not playlist["items"]:
                raise ValueError("A playlist needs at least one video or photo.")
            if pid is not None and pid not in self.settings["playlists"]:
                raise ValueError("That playlist does not exist.")
            pid = pid or secrets.token_hex(4)
            self.settings["playlists"][pid] = playlist
            self.save()
            return pid

    def set_schedule(self, rules):
        with self.lock:
            clean = clean_schedule(rules)
            known = {r["play"] for r in self.settings["schedule"]}  # may be missing after an import
            for r in clean:
                if r["play"] != OFF and r["play"] not in known:
                    self.check_ref(r["play"])
            self.settings["schedule"] = clean
            self.save()

    def export(self):
        """The choices people made, without the videos, the password and the key."""
        with self.lock:
            return {"pisync": 1, "exported": time.strftime("%Y-%m-%d %H:%M", time.gmtime(local_time())),
                    **{k: self.settings[k] for k in EXPORTED}}

    def restore(self, data):
        """Replaces the settings by an export. Checks everything before changing anything.
        Videos may be missing: they play as soon as they are uploaded again."""
        if not isinstance(data, dict) or data.get("pisync") != 1:
            raise ValueError("This is not a file with pisync settings.")
        try:
            screens = {}
            for node, pair in data["screens"].items():
                if len(pair) != 2 or not all(ref is None or isinstance(ref, str) for ref in pair):
                    raise ValueError
                screens[node] = [ref or None for ref in pair]
            new = {"screens": screens, "schedule": clean_schedule(data["schedule"]),
                   "pis": {node: clean_pi(p["label"], p["off"], p.get("rotate") or [0, 0])
                           for node, p in data["pis"].items()},
                   "playlists": {str(pid): clean_playlist(p["name"], p["items"])
                                 for pid, p in data["playlists"].items()}}
            hwdec, backup, timezone = str(data["hwdec"]), data["backup"], str(data["timezone"])
            reboot = clean_reboot(data["reboot"]) if "reboot" in data else None     # not in older files
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ValueError("This file with settings is damaged.") from None
        with self.lock:
            if backup and (backup == CFG["name"] or backup not in self.nodes):
                backup = self.settings["backup"]        # that Pi is not here
            self.configure(hwdec, backup, timezone, data.get("wait", ""), reboot)   # checks these first
            self.settings.update(new)
            self.save()

    def drop_ref(self, ref):
        """Takes a deleted video or playlist off the screens and the schedule."""
        for pair in self.settings["screens"].values():
            pair[:] = [None if f == ref else f for f in pair]
        self.settings["schedule"] = [r for r in self.settings["schedule"] if r["play"] != ref]

    def delete_playlist(self, pid):
        with self.lock:
            self.settings["playlists"].pop(pid, None)
            self.drop_ref(f"playlist:{pid}")
            self.save()

    def configure_pi(self, node, label, off, rotate):
        with self.lock:
            self.settings["pis"][node] = clean_pi(label, off, rotate)
            self.save()

    def configure(self, hwdec, backup, timezone, wait, reboot):
        """wait: what a short video does until the longest one ends.
        reboot: when all Pis reboot by themselves, never if it has no days."""
        if not re.fullmatch(r"[a-z0-9,-]{1,60}", hwdec):
            raise ValueError("bad decoding setting")
        if timezone and timezone not in all_zones():
            raise ValueError("That time zone does not exist.")
        if wait not in (None, "", "freeze", "black"):
            raise ValueError("bad choice for short videos")
        if reboot is not None:
            reboot = clean_reboot(reboot)
        with self.lock:
            if backup and backup != self.settings["backup"] and (backup == CFG["name"] or backup not in self.nodes):
                raise ValueError("Choose a slave for the copy.")
            self.settings["hwdec"], self.settings["backup"] = hwdec, backup
            if timezone is not None:
                self.settings["timezone"] = timezone
                set_zone(timezone)
            if wait is not None:
                self.settings["wait"] = wait
            if reboot is not None:
                self.settings["reboot"] = reboot
            self.save()

    def delete(self, name):
        with self.lock:
            path = MEDIA / clean_name(name)
            self.remember_deleted(path)
            path.unlink()
            for playlist in self.settings["playlists"].values():
                playlist["items"] = [i for i in playlist["items"] if i["file"] != name]
            self.drop_ref(name)
            self.save()

    def remember_deleted(self, path):
        """Slaves only remove a video for good when it is on this list."""
        self.settings["deleted"] = [*self.settings["deleted"], file_id(path)][-200:]

    def forget(self, node):
        with self.lock:
            self.nodes.pop(node, None)
            self.settings["screens"].pop(node, None)
            self.settings["pis"].pop(node, None)
            for rule in self.settings["schedule"]:
                kept = [x for x in rule["screens"] if x[0] != node]
                rule["days"] = rule["days"] if kept or not rule["screens"] else []
                rule["screens"] = kept
            self.settings["schedule"] = [r for r in self.settings["schedule"] if r["days"]]
            if self.settings["backup"] == node:
                self.settings["backup"] = None
            self.save()

    def restart(self):
        with self.lock:
            self.epoch = time.monotonic() + 1

    def check_not_moving(self):
        if self.moving:
            raise ValueError(f"{self.moving} is becoming the master. Try again when that is done.")

    def promote(self, name, node):
        """Makes another Pi the master, and this one a slave. node is our own Node."""
        with self.lock:
            self.check_not_moving()
            target = self.nodes.get(name)
            if name == CFG["name"] or not target or time.monotonic() - target["seen"] > 8:
                raise ValueError(f"{name} is not online as a slave.")
            self.moving, self.trouble = name, ""    # from here on nothing can be changed
        threading.Thread(target=self.move, args=(name, target["ip"], node), daemon=True).start()

    def move(self, name, ip, node):
        try:
            files = self.state()["files"]
            ask(ip, "PUT", "/api/takeover", {}, timeout=3 * 3600, key=self.settings["key"])   # it copies everything first
            for _ in range(30):
                host = find_master([f"{name}.local", ip])
                if host:
                    break
                time.sleep(1)
            else:
                raise OSError("it did not come back as master")
            # What the new master has too, is only a copy here.
            there = ask(host, "GET", "/api/handover", key=self.settings["key"])["files"]
            for file, info in files.items():
                if there.get(file, {}).get("id") == info["id"] and (MEDIA / file).exists() and file_id(MEDIA / file) == info["id"]:
                    (MEDIA / file).replace(CACHE / f"{info['id']}-{file}")
            save_config(role="slave", master=host)
            node.restart_soon()
        except Exception as e:
            log("moving the master failed:", repr(e))
            self.moving, self.trouble = None, f"{name} could not become the master: {e}"

    def split(self, name):
        """Lets a Pi leave this group and go on as its own master."""
        with self.lock:
            node = self.nodes.get(name)
            if name == CFG["name"] or not node or time.monotonic() - node["seen"] > 8:
                raise ValueError(f"{name} is not online as a slave.")
        ask(node["ip"], "PUT", "/api/setup", {"role": "alone", "now": True}, timeout=60, key=self.settings["key"])
        # It stops reporting to us in a moment. Don't wait for that, as the Pi itself may
        # be waiting for our answer.
        threading.Timer(1.5, self.forget, [name]).start()

    def add(self, host, password):
        """Makes the Pi at this address a slave of this one."""
        host = clean_host(host)
        try:
            info = ask(host, "GET", "/api/node")
        except (OSError, ValueError, http.client.HTTPException):
            raise ValueError(f"No Pi with pisync answered at {host}.") from None
        if info["name"] == CFG["name"]:
            raise ValueError("That is this Pi, or one with the same name.")
        hosts = [f"{CFG['name']}.local", own_ip()]
        ask(host, "PUT", "/api/setup", {"role": "slave", "hosts": hosts, "password": password,
                                        "key": self.settings["key"]}, timeout=30, key=self.settings["key"])


def probe(path, name):
    image = is_image(name)
    try:
        info = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json", "-show_entries",
             "stream=codec_name,width,height,avg_frame_rate:format=duration", str(path)],
            capture_output=True, timeout=30, check=True).stdout)
        s = info["streams"][0]
        out = {"duration": 0, "codec": s["codec_name"], "width": s["width"], "height": s["height"],
               "fps": 0, "image": image}
        if not image:
            num, den = map(int, s["avg_frame_rate"].split("/"))
            out.update(duration=float(info["format"]["duration"]), fps=round(num / den, 2))
        return out
    except Exception as e:
        log("cannot read", path.name, repr(e))
        return {"duration": 0, "codec": "unreadable", "width": 0, "height": 0, "fps": 0, "image": image}


def shrink(path, name, size=3840):
    """Photos from a phone or camera are larger than a Pi can show."""
    small = path.with_name(path.name + Path(name).suffix.lower())
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-frames:v", "1", "-q:v", "2", "-vf",
                        f"scale={size}:{size}:force_original_aspect_ratio=decrease", "-update", "1", str(small)],
                       capture_output=True, timeout=120, check=True)
        small.replace(path)
    except subprocess.SubprocessError:
        raise ValueError("this photo is too large, make it smaller first") from None
    finally:
        small.unlink(missing_ok=True)


def clean_name(name):
    name = re.sub(r"[^\w .()-]", "_", os.path.basename(name)).strip().lstrip(".")
    if not name:
        raise ValueError("bad file name")
    return name


# What an export contains.
EXPORTED = ("screens", "pis", "hwdec", "playlists", "schedule", "backup", "timezone", "wait", "reboot")


def clean_pi(label, off, rotate):
    """label is the name shown on the web page, off the ports that stay unused."""
    off = sorted({int(i) for i in off})
    if not set(off) <= {0, 1}:
        raise ValueError("bad screen")
    rotate = [int(a) for a in rotate]
    if len(rotate) != 2 or not set(rotate) <= {0, 90, 180, 270}:
        raise ValueError("bad rotation")
    return {"label": str(label).strip()[:40], "off": off, "rotate": rotate}


def clean_playlist(name, items):
    clean = []
    for item in items:
        seconds = float(item.get("seconds") or 10)
        if not 1 <= seconds <= 86400:
            raise ValueError("Show a photo for at least 1 second.")
        clean.append({"file": str(item["file"]), "seconds": seconds})
    name = str(name).strip()[:40]
    if not name or len(clean) > 200:
        raise ValueError("A playlist needs a name, and can have up to 200 videos and photos.")
    return {"name": name, "items": clean}


def is_time(text):
    return bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(text)))


def clean_reboot(reboot):
    days = sorted({int(d) for d in reboot["days"]})
    if not set(days) <= set(range(7)):
        raise ValueError("bad day")
    if not is_time(reboot["time"]):
        raise ValueError("Fill in the time of the reboot.")
    return {"days": days, "time": reboot["time"]}


def clean_schedule(rules):
    clean = []
    for r in rules:
        days = sorted({int(d) for d in r["days"]})
        if not days or not set(days) <= set(range(7)):
            raise ValueError("Choose at least one day.")
        if not all(is_time(t) for t in (r["from"], r["to"])):
            raise ValueError("Fill in both times.")
        screens = [[str(n), int(i)] for n, i in r["screens"]]
        if any(i not in (0, 1) for _, i in screens):
            raise ValueError("bad screen")
        clean.append({"days": days, "from": r["from"], "to": r["to"],
                      "play": str(r["play"]), "screens": screens})
    if len(clean) > 100:
        raise ValueError("Use at most 100 rules.")
    return clean


# The icon for the home screen of a phone, 192x192. Here, so that an update brings it along.
ICON = base64.b64decode("""
iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAMAAABlApw1AAAACXBIWXMAAAAAAAAAAQCEeRdzAAADAFBMVEUMDhJJSk2FhojCw8T/
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
//8A/wD8qh6eAAABAHRSTlP/////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
////////////////////////////////////////////////////////////////////////////////////////////////////
//////////////////////////////////////////////////////////////8AU/cHJQAAAf9JREFUeJzt3AtOw0AMRdEk0/2v
GYUC6ieQ2n7q+KF7F+CZo1RKWoYsCxERERERERERERERERERERH9j9Z1jEu620n5KWPb0tsvbF4H2MsR1tqiSkCKsFXXlALigvr+
tYDLGgTUVxQDggLBBVADxrsvgBoQugSKCwDgschnqHgLuzYToFhPDrj8tlsAL6wnHwgguJ58IIDgevKBYsB2dOdzAhzeu70ABwQ3
wBPBD/BAcATcETwBNwRXwA/BF/BFcAZ8ErwBy/1PmoaA2kAAAAAA0I6W/9T3boD8Dw7vBwgIswFlwnzAcvjl3wlQI7QAVD5HTQB5
QhtAltAIkCO0AmQIzQBxQjtAlNAQECO0BEQITQGv35y7Al4+GdYTEDjY1hEQOpfXDxA8VtgOYH4jM3+UMH+Yy52pbQPIHgluAsif
aG4BqBzIbgConSefDlAeh58AqG5/MqC+fX5eL41W7B8AAAAAIqPXURk4HbDft4wB19uuLeD7qcEVYH7oz/zYpfnB14dHZjfA0xO/
F+DgC4sT4PD7lhPgdD35QADB9eQDAQTXkw8EEFxPPvAk+3+IbgmIvBuj/FqSPQB/zDtN8RkSA2JvV1FcAjEgtH+JQAuY8HobKWDG
C4aUgOjLeSQEHWDk9r8TtvkvCRtrevtERERERERERERERERERERE1KwPH4vAj1iIQlcAAAAASUVORK5CYII=
""")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 60
    master = None       # only on the master
    node = None

    def log_message(self, *args):
        pass

    def security(self):
        """The password (None if there is none) and the key of this group of Pis."""
        if self.master:
            return self.master.settings["auth"], self.master.settings["key"]
        return (self.node.state or {}).get("auth"), CFG.get("key", "")

    def allowed(self):
        auth, key = self.security()
        if not auth:
            return True
        given = self.headers.get("X-Pisync-Key", "")
        if key and hmac.compare_digest(given.encode(), key.encode()):
            return True
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "pisync" and valid_session(auth, key, value):
                return True
        password = self.headers.get("X-Pisync-Password")    # the converter
        return bool(password) and right_password(auth, urllib.parse.unquote(password))

    def refuse(self):
        self.close_connection = True        # there may be an unread upload
        self.reply({"error": "Log in first."}, code=401)

    def reply_with_session(self):
        auth, key = self.security()
        value = new_session(auth, key) if auth else ""
        self.reply({"ok": True}, cookie=f"pisync={value}; Path=/; HttpOnly; SameSite=Strict; "
                                        f"Max-Age={30 * 86400 if value else 0}")

    def reply(self, body, ctype="application/json", code=200, cookie=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def handle_safely(self, fn):
        try:
            fn()
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            self.close_connection = True
            log("request failed", self.path, repr(e))
            try:
                self.reply({"error": str(e)}, code=400)
            except OSError:
                pass

    def do_GET(self):
        self.handle_safely(self.get)

    def do_PUT(self):
        # Changes only use PUT, so other websites in a browser can't trigger them.
        self.handle_safely(self.put)

    def get(self):
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path == "/":
            self.reply((HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/icon.png":
            self.reply(ICON, "image/png")
        elif path == "/api/node":
            login = self.allowed()
            self.reply({"name": CFG["name"], "role": CFG["role"], "login": login,
                        "protected": bool(self.security()[0]), **(self.node.info() if login else {})})
        elif path != "/api/time" and not self.allowed():
            self.refuse()
        elif path == "/api/preview":
            self.preview(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
        elif not self.master:
            self.reply({"error": "this Pi is a slave"}, code=404)
        elif path == "/api/time":
            self.reply({"t": time.monotonic(), "wall": local_time()})
        elif path == "/api/export":
            self.reply(self.master.export())
        elif path == "/api/timezones":
            self.reply({"system": system_zone(), "zones": all_zones()})
        elif path == "/api/handover":       # everything the next master needs
            self.reply(self.master.state())
        elif path == "/api/app":
            self.reply({f: (HERE / f).read_text(encoding="utf-8") for f in APP_FILES})
        elif path == "/api/overview":
            self.reply(self.master.overview())
        elif path.startswith("/media/"):
            with open(MEDIA / clean_name(path[7:]), "rb") as f:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(f, self.wfile, 1 << 20)
        else:
            self.reply({"error": "not found"}, code=404)

    def preview(self, query):
        """A small picture of what a screen plays. The master asks the other Pis for theirs."""
        index, name = int(query["index"][0]), query.get("node", [CFG["name"]])[0]
        if name == CFG["name"]:
            picture = self.node.preview(index)
        else:
            node = self.master and self.master.nodes.get(name)
            picture = None
            if node and time.monotonic() - node["seen"] < 8:
                c = http.client.HTTPConnection(node["ip"], CFG["port"], timeout=10)
                try:
                    c.request("GET", f"/api/preview?index={index}", headers={"X-Pisync-Key": CFG.get("key", "")})
                    r = c.getresponse()
                    picture = r.read(2_000_000) if r.status == 200 else None
                except (OSError, http.client.HTTPException):
                    pass
                finally:
                    c.close()
        if picture:
            self.reply(picture, "image/jpeg")
        else:
            self.reply({"error": "no picture"}, code=404)

    def put(self):
        url = urllib.parse.urlsplit(self.path)
        size = int(self.headers["Content-Length"])
        if size < 0:
            raise ValueError("bad request")
        big = url.path in ("/api/upload", "/api/update")
        if big and not self.allowed():
            return self.refuse()
        if url.path == "/api/update":
            return self.update(size)
        if url.path == "/api/upload":
            if not self.master:
                raise ValueError(f"this Pi is a slave, upload to {CFG['master']}")
            self.master.check_not_moving()
            return self.upload(urllib.parse.parse_qs(url.query)["name"][0], size)
        if size > 2_000_000:
            raise ValueError("request too large")
        body = json.loads(self.rfile.read(size) or b"{}")
        if url.path == "/api/report":       # other Pis, checked by the master itself
            if self.master:
                return self.reply(self.master.report(body, self.client_address[0],
                                                     self.headers.get("X-Pisync-Key", ""),
                                                     self.headers.get("X-Pisync-Token", "")))
            # It still thinks we are the master.
            return self.reply({"moved": [h for h in (CFG["master"], self.node.link.address) if h]})
        auth, _ = self.security()
        if url.path == "/api/login":
            if auth and not right_password(auth, body["password"]):
                raise ValueError("Wrong password.")
            return self.reply_with_session()
        if url.path == "/api/logout":
            return self.reply({"ok": True}, cookie="pisync=; Path=/; Max-Age=0")
        if not self.allowed():
            if url.path != "/api/setup":
                return self.refuse()
            if not body.get("password"):
                raise ValueError("That Pi has its own password. Fill it in to add the Pi.")
            if not right_password(auth, body["password"]):
                raise ValueError("The password of that Pi is different.")
        if url.path == "/api/setup":
            self.node.setup(body["role"], body.get("hosts") or [], body.get("key"), body.get("now"))
            return self.reply({"ok": True})
        if not self.master:
            if url.path == "/api/takeover":
                self.node.become_master(online=True)
                return self.reply({"ok": True})
            raise ValueError("this Pi is a slave")
        self.master.check_not_moving()
        if url.path == "/api/promote":
            self.master.promote(str(body["node"]), self.node)
        elif url.path == "/api/split":
            self.master.split(str(body["node"]))
        elif url.path == "/api/add":
            self.master.add(body["host"], body.get("password") or "")
        elif url.path == "/api/password":
            self.master.set_password(str(body.get("current") or ""), str(body["password"]),
                                     body.get("keep") or [])
            return self.reply_with_session()
        elif url.path == "/api/approve":
            self.master.approve(str(body["id"]), bool(body["ok"]))
        elif url.path == "/api/command":
            self.master.command(body["node"], body["do"])
        elif url.path == "/api/playlist":
            pid = self.master.set_playlist(body.get("id"), body["name"], body["items"])
            return self.reply({"ok": True, "id": pid})
        elif url.path == "/api/playlist-delete":
            self.master.delete_playlist(body["id"])
        elif url.path == "/api/import":
            self.master.restore(body)
        elif url.path == "/api/schedule":
            self.master.set_schedule(body["rules"])
        elif url.path == "/api/assign":
            index = int(body["index"])
            if index not in (0, 1):
                raise ValueError("bad screen")
            self.master.assign(str(body["node"]), index, body["file"])
        elif url.path == "/api/pi":
            self.master.configure_pi(str(body["node"]), body["label"], body["off"],
                                     body.get("rotate") or [0, 0])
        elif url.path == "/api/settings":
            self.master.configure(str(body["hwdec"]), body.get("backup"), body.get("timezone"),
                                  body.get("wait"), body.get("reboot"))
        elif url.path == "/api/delete":
            self.master.delete(body["name"])
        elif url.path == "/api/forget":
            self.master.forget(body["node"])
        elif url.path == "/api/restart":
            self.master.restart()
        else:
            return self.reply({"error": "not found"}, code=404)
        self.reply({"ok": True})

    def update(self, size):
        if not self.master:
            raise ValueError("Update on the master, the other Pis follow.")
        self.master.check_not_moving()
        if not self.master.settings["auth"]:
            raise ValueError("Set a password first. Without one, anyone on the network could install programs.")
        if size > 20_000_000:
            raise ValueError("This is not a ZIP of pisync.")
        tmp = DATA / f".package-{threading.get_ident()}"
        try:
            with open(tmp, "wb") as f:
                copy_exactly(self.rfile, f, size)
            version = install_app(read_package(tmp))
        finally:
            tmp.unlink(missing_ok=True)
        self.reply({"ok": True, "version": version})
        self.node.restart_soon()

    def upload(self, name, size):
        name = clean_name(name)
        if size > shutil.disk_usage(MEDIA).free - SPARE:
            raise ValueError("not enough space on the master")
        tmp = MEDIA / f".upload-{threading.get_ident()}"
        try:
            with open(tmp, "wb") as f:
                copy_exactly(self.rfile, f, size)
            info = probe(tmp, name)
            if not (info["width"] if info["image"] else info["duration"]):
                raise ValueError("this is not a video or photo that can be shown")
            if info["image"] and max(info["width"], info["height"]) > 3840:
                shrink(tmp, name)
            with self.master.lock:
                self.master.check_not_moving()
                if (MEDIA / name).exists():
                    self.master.remember_deleted(MEDIA / name)
                    self.master.save()
                tmp.replace(MEDIA / name)
        finally:
            tmp.unlink(missing_ok=True)
        self.reply({"ok": True, "name": name})


def copy_exactly(src, dst, size):
    while size:
        chunk = src.read(min(size, 1 << 20))
        if not chunk:
            raise ConnectionError("transfer was cut off")
        dst.write(chunk)
        size -= len(chunk)
    to_card(dst)


# ------------------------------------------------------------ every node ---

class Link:
    """Talks to the master and tracks the difference between both clocks."""

    def __init__(self):
        self.host = "127.0.0.1" if IS_MASTER else CFG["master"]
        self.offset = 0.0 if IS_MASTER else None
        self.rtt = 0.0
        self.wall = None        # the master's clock on the wall minus its reference clock
        self.address = None     # the master's IP, once it has answered (slaves only)

    def connect(self):
        return http.client.HTTPConnection(self.host, CFG["port"], timeout=5)

    def headers(self):
        return {"X-Pisync-Key": CFG.get("key", "")}

    def report(self, status):
        c = self.connect()
        try:
            c.request("PUT", "/api/report", json.dumps(status),
                      {**self.headers(), "X-Pisync-Token": CFG["token"]})
            r = c.getresponse()
            body = r.read()
            if r.status != 200:
                raise OSError(f"master answered {r.status}")
            state = json.loads(body)
            if not IS_MASTER and "moved" not in state and c.sock:
                self.address = c.sock.getpeername()[0]
            return state
        finally:
            c.close()

    def sync_clock(self):
        if IS_MASTER:
            return
        c = self.connect()
        try:
            c.connect()
            c.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            best = None
            for _ in range(10):
                t0 = time.monotonic()
                c.request("GET", "/api/time")
                answer = json.loads(c.getresponse().read())
                t = answer["t"]
                self.wall = answer["wall"] - t if "wall" in answer else None
                t1 = time.monotonic()
                if best is None or t1 - t0 < best[0]:
                    best = (t1 - t0, t - (t0 + t1) / 2)
                time.sleep(0.02)
            # A slow answer means a busy network: keep the old value then,
            # unless the master rebooted and its clock really changed.
            if self.offset is None or best[0] < 0.02 or abs(best[1] - self.offset) > 0.5:
                self.rtt, self.offset = best
        finally:
            c.close()

    def now(self):
        return time.monotonic() + (self.offset or 0.0)

    def wall_time(self):
        """The master's clock, so all screens change at the same moment."""
        if IS_MASTER or self.wall is None or self.offset is None:
            return local_time()
        return self.now() + self.wall

    def download(self, name, info, dest):
        tmp = dest.with_name(".dl-" + dest.name)
        c = self.connect()
        try:
            c.request("GET", "/media/" + urllib.parse.quote(name), headers=self.headers())
            r = c.getresponse()
            if r.status != 200 or int(r.headers["Content-Length"]) != info["size"]:
                raise OSError("video changed or is missing on the master")
            with open(tmp, "wb") as f:
                copy_exactly(r, f, info["size"])
            mtime = int(info["id"].split("-")[0], 16)
            os.utime(tmp, ns=(mtime, mtime))        # keeps the id the same everywhere
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
            c.close()


class Player:
    """One mpv process, full screen on one HDMI output."""

    def __init__(self, index, link):
        self.index, self.link = index, link
        self.output = CFG["outputs"][index]
        self.sock_path = str(DATA / f"mpv{index}.sock")
        self.proc = self.sock = None
        self.buf = b""
        self.wanted = None      # a tuple of (path, seconds, is it a photo, id)
        self.item = None        # which one of those is on now, from 0
        self.wait = ""          # what to do when done before the longest: "freeze" or "black"
        self.cycle = 0          # seconds of the longest, or 0 to just repeat
        self.hwdec = "v4l2m2m-copy"
        self.epoch = 0.0
        self.error = None       # seconds away from where we should be
        self.message = "no video"
        self.enabled = True     # can be turned off on the web page
        self.off = False        # turned off by the schedule
        self.rotate = 0
        self.output_state = None    # what we last told the desktop
        self.output_retry = -99
        self.label = ""
        self.identify_until = 0
        self.waiting = False    # until this Pi is approved on the dashboard
        self.picture_file = Path(tempfile.gettempdir()) / f"pisync-{CFG['name']}-{index}.jpg"
        self.picture = None     # the last preview
        self.picture_at = -99
        self.picture_lock = threading.Lock()
        self.picture_wanted, self.picture_done = threading.Event(), threading.Event()
        self.connected = connected(self.output)
        self.seen = -99         # when a screen was last connected
        self.card = None        # the startup information now on the screen
        self.card_host = None
        self.card_end = None if CFG["info_seconds"] else 0      # when it goes away; 0 = it is done

    def blocked(self):
        """Why this port can't be used now, or None. Without its own screen,
        mpv would open on top of the video on the other one."""
        now = time.monotonic()
        if connected(self.output):
            self.seen = now
        else:
            self.output_state = None    # it may come back with other settings
        self.connected = now - self.seen < 1    # ignore very short dropouts
        if not self.enabled:
            return "turned off"
        if not self.connected:
            return "no screen connected"
        return "off, as scheduled" if self.dark() else None

    def dark(self):
        """Off by the schedule. The startup information and identify still come on
        then, or nobody could find or set up this Pi."""
        information = self.card_end != 0 or time.monotonic() < self.identify_until
        return self.off and not (self.enabled and information)

    def set_output(self):
        """Turns the screen itself on or off, and rotates it."""
        state = (not self.dark(), self.rotate)
        now = time.monotonic()
        if state == self.output_state or now < self.output_retry or not os.environ.get("WAYLAND_DISPLAY"):
            return
        on, rotate = state
        # A fixed place for each screen, or they overlap after both were off.
        options = (["--on", "--pos", f"{self.index * 4000},0", "--transform", str(rotate or "normal")]
                   if on else ["--off"])
        try:
            subprocess.run(["wlr-randr", "--output", self.output, *options],
                           capture_output=True, text=True, timeout=10, check=True)
            self.output_state = state
        except (OSError, subprocess.SubprocessError) as e:
            log(self.output, "cannot be changed:", getattr(e, "stderr", None) or repr(e))
            self.output_retry = now + 10

    def start(self):
        self.stop()
        self.card = None
        Path(self.sock_path).unlink(missing_ok=True)
        self.proc = subprocess.Popen(
            ["mpv", "--no-config", "--idle=yes", "--force-window=yes", "--no-audio",
             "--prefetch-playlist=yes", "--fs", f"--fs-screen-name={self.output}",
             f"--screen-name={self.output}", "--osc=no", "--osd-level=0",
             "--cursor-autohide=always", "--no-input-default-bindings", "--no-terminal",
             "--profile=fast", "--keep-open=no", f"--hwdec={self.hwdec}",
             f"--input-ipc-server={self.sock_path}", *CFG["mpv_args"]])
        for _ in range(100):
            try:
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.settimeout(5)
                self.sock.connect(self.sock_path)
                self.buf = b""
                return
            except OSError:
                self.sock.close()
                if self.proc.poll() is not None:
                    break
                time.sleep(0.1)
        raise OSError("mpv did not start")

    def stop(self):
        if self.sock:
            self.sock.close()
            self.sock = None
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc = None

    def command(self, *args, **named):
        command = {"name": args[0], **named} if named else args
        self.sock.sendall(json.dumps({"command": command, "request_id": 1}).encode() + b"\n")
        while True:
            while b"\n" not in self.buf:
                data = self.sock.recv(65536)
                if not data:
                    raise OSError("mpv stopped")
                self.buf += data
            line, self.buf = self.buf.split(b"\n", 1)
            msg = json.loads(line)
            if msg.get("request_id") == 1 and "error" in msg:
                return msg.get("data") if msg["error"] == "success" else None

    def show_card(self):
        """Shows where the web page is, the first time this screen comes on or when
        asked to. It lies on top of the video, which gets in sync underneath."""
        now, seconds = time.monotonic(), CFG["info_seconds"]
        identify = now < self.identify_until
        if self.card_end == 0 and not identify:
            if self.card:
                self.card = None
                self.command("osd-overlay", id=1, format="none", data="")
            return
        if self.card_end is None:
            self.card_end = now + 3 * seconds       # leaves time for a slow network
        ip = own_ip(self.link.address)
        host = ip if IS_MASTER else self.link.address
        if host and not self.card_host and self.card_end:
            self.card_end = now + seconds
        self.card_host = host
        # Without a master, a slave shows its own page, where that can be fixed.
        url = f"http://{host or ip}:{CFG['port']}" if host or ip else None
        if now >= self.card_end:
            self.card_end = 0
            if not identify:
                return self.show_card()
        w, h = self.command("get_property", "osd-width"), self.command("get_property", "osd-height")
        if not w or not h:
            return      # the window is not there yet
        if identify:
            lines = [f"{self.label or CFG['name']}, HDMI {self.index}", url or "No network"]
        elif self.waiting and host:
            lines = [url, f"Open this and approve {CFG['name']} to let it join"]
        elif host:
            lines = [url, "Scan or open this to change videos and settings"]
        elif not ip:
            lines = ["Waiting for the network", "Check the network cable"]
        else:
            lines = [url, f"Looking for the master, {CFG['master']}. Scan to set up this Pi"]
        lines.append(f"{CFG['name']} ({CFG['role']}), {ip or 'no IP address'}, HDMI {self.index}")
        if self.card != (url, lines, w, h):
            self.card = (url, lines, w, h)
            # The shortest side counts as 720, so it also fits on upright screens.
            w, h = round(w * 720 / min(w, h)), round(h * 720 / min(w, h))
            self.command("osd-overlay", id=1, format="ass-events", res_x=w, res_y=h,
                         data=info_card(url, lines, w, h), z=1)

    def take_picture(self):
        """Saves the current frame. Runs in between the sync steps, as only we talk to mpv."""
        self.picture_wanted.clear()
        self.picture_file.unlink(missing_ok=True)
        self.command("screenshot-to-file", str(self.picture_file), "video")
        self.picture_done.set()

    def preview(self):
        """A small JPEG of what is playing, at most one every few seconds. Called by the web page."""
        if not self.wanted or self.message not in ("playing", "waiting"):
            return None
        with self.picture_lock:
            if time.monotonic() - self.picture_at < 4:
                return self.picture
            self.picture_done.clear()
            self.picture_wanted.set()
            self.picture = None
            try:
                if self.picture_done.wait(3) and self.picture_file.exists():
                    self.picture = subprocess.run(
                        ["nice", "-n", "19", "ffmpeg", "-v", "error", "-i", str(self.picture_file), "-vf",
                         "scale=480:480:force_original_aspect_ratio=decrease", "-q:v", "5", "-f", "mjpeg", "-"],
                        capture_output=True, timeout=10, check=True).stdout
            except (OSError, subprocess.SubprocessError) as e:
                log(self.output, "no preview:", repr(e))
            finally:
                self.picture_wanted.clear()
                self.picture_file.unlink(missing_ok=True)
                self.picture_at = time.monotonic()
            return self.picture

    def load(self, items):
        """Gives mpv the videos and photos to repeat."""
        self.item = None
        self.command("set_property", "speed", 1.0)
        if not items:
            self.command("stop")
            return
        self.command("set_property", "pause", False)
        for i, (path, _, _, _) in enumerate(items):
            # A photo stays until we go on, as only we know the time.
            self.command("loadfile", url=path, flags="append" if i else "replace",
                         options={"image-display-duration": "inf"})

    def repeat(self, count, on):
        """Lets mpv start again by itself, or stop at the last frame."""
        self.command("set_property", "loop-file", "inf" if on and count == 1 else "no")
        self.command("set_property", "loop-playlist", "inf" if on and count > 1 else "no")
        self.command("set_property", "keep-open", "no" if on else "yes")

    def cover(self, on):
        """A black screen on top of the video, but below the startup information."""
        self.command("osd-overlay", id=2, format="ass-events" if on else "none", res_x=1280, res_y=720,
                     data=r"{\an7\pos(0,0)\bord0\shad0\1c&H000000&\1a&H00&\p1}m 0 0 l 1280 0 1280 720 0 720{\p0}"
                     if on else "", z=0)

    def start_again(self, count, moment):
        """Gets the first frame ready, and starts it at the given moment."""
        self.command("set_property", "pause", True)
        self.command("set_property", "speed", 1.0)
        if count > 1:
            self.command("playlist-play-index", 0)
        else:
            self.command("seek", 0, "absolute+exact")
        time.sleep(max(0, moment - self.link.now()))
        self.command("set_property", "pause", False)

    def drift(self, starts, period):
        """How far we are behind (+) or ahead (-). Median, as mpv reports whole frames."""
        samples = []
        for _ in range(7):
            item = self.command("get_property", "playlist-pos")
            pos = self.command("get_property", "time-pos")
            if pos is not None and item is not None and 0 <= item < len(starts):
                e = (self.link.now() - self.epoch - starts[item] - pos) % period
                samples.append(e - period if e > period / 2 else e)
            time.sleep(0.015)
        return statistics.median(samples) if samples else None

    def run(self):
        waited = False
        while True:
            try:
                reason = self.blocked()
                if reason:
                    self.stop()
                    self.item = None
                    if self.connected:
                        self.set_output()
                    self.message, self.error, waited = reason, None, True
                    time.sleep(1)
                    continue
                if waited:
                    waited = False
                    time.sleep(2)       # give the desktop time to add the new screen
                    self.set_output()
                    time.sleep(1)
                self.set_output()
                self.start()
                self.loop()
                waited = True           # the screen was unplugged or turned off
            except Exception as e:
                self.message, self.error = str(e), None
                log(self.output, repr(e))
                time.sleep(2)

    def loop(self):
        loaded = hwdec = None
        starts, total = [], 0
        lead = 0.2              # how long a jump takes; learned from earlier jumps
        jumped_at = None
        loaded_at = 0
        repeating = None        # does mpv start again by itself?
        held = covered = False  # waiting for the longest video to end
        while not self.blocked():
            self.set_output()
            self.show_card()
            if self.picture_wanted.is_set():
                self.take_picture()
            wanted = self.wanted
            if self.hwdec != hwdec:
                hwdec = self.hwdec
                self.command("set_property", "hwdec", hwdec)
            if wanted != loaded:
                loaded, jumped_at, self.error = wanted, None, None
                repeating, held = None, False
                if covered:
                    self.cover(False)
                    covered = False
                loaded_at = time.monotonic()
                self.load(wanted)
                starts, total = [], 0
                for _, seconds, _, _ in wanted or ():
                    starts.append(total)
                    total += seconds
                self.message = "loading" if wanted else "no video"
                time.sleep(0.5)
                continue
            if not wanted or len(wanted) == 1 and wanted[0][2]:     # nothing, or a single photo
                idle = self.command("get_property", "idle-active")
                if idle is None:
                    raise OSError("mpv is not answering")
                if wanted:
                    if idle:
                        raise OSError("photo cannot be shown")
                    self.item, self.message = 0, "playing"
                else:
                    self.message = "no video"       # it may have been off before
                time.sleep(0.5)
                continue

            wait, period = self.wait, max(total, self.cycle)
            waits = period > total + 0.05
            if repeating != (not waits):
                repeating = not waits
                self.repeat(len(wanted), repeating)
            now = (self.link.now() - self.epoch) % period
            if waits and now >= total:
                # Done. Stay on the last frame, or go black, until all screens start again.
                self.error, self.message, jumped_at = None, "waiting", None
                self.item, loaded_at = len(wanted) - 1, time.monotonic()
                if covered != (wait == "black"):
                    covered = wait == "black"
                    self.cover(covered)
                if not held:
                    held = True
                    time.sleep(0.1)     # it may be a few frames behind
                    last, seconds, photo = len(wanted) - 1, wanted[-1][1], wanted[-1][2]
                    if self.command("get_property", "playlist-pos") != last:
                        self.command("playlist-play-index", last)
                        time.sleep(0.5)
                    if not photo and (self.command("get_property", "time-pos") or 0) < seconds - 0.5:
                        self.command("seek", max(0, seconds - 0.2), "absolute+exact")
                        self.command("set_property", "pause", False)
                left = period - (self.link.now() - self.epoch) % period
                if left > 0.8:
                    time.sleep(min(0.3, left - 0.7))
                elif left < period - total:         # not past the start yet
                    ready = 0.5 if len(wanted) > 1 else 0.3
                    moment = self.link.now() + left
                    time.sleep(max(0, left - ready))
                    self.start_again(len(wanted), moment)
                    if covered:
                        self.cover(False)
                        covered = False
                    held = False
                continue
            if held or covered:     # the choice or the longest video changed meanwhile
                self.command("set_property", "pause", False)
                if covered:
                    self.cover(False)
                held = covered = False
            due = bisect.bisect_right(starts, now) - 1      # what should be on now
            left = starts[due] + wanted[due][1] - now
            item = self.command("get_property", "playlist-pos")
            if item is None or not 0 <= item < len(wanted):
                if time.monotonic() - loaded_at > 15:
                    raise OSError("video does not play")
                time.sleep(0.2)
                continue
            self.item = item
            after = (due + 1) % len(wanted)
            if waits and due == len(wanted) - 1:
                left = 999      # nothing comes after this one
            if wanted[due][2] or wanted[item][2]:
                # Photos have no time of their own, so change at the right moment.
                loaded_at = time.monotonic()
                self.error, self.message, jumped_at = None, "playing", None
                if item == after and left < 0.5:
                    time.sleep(left)
                elif wanted[due][2] and item == due and left < 0.4:
                    time.sleep(max(0, left - 0.1))      # loading takes about this long
                    self.command("playlist-play-index", after)
                    time.sleep(0.2)
                elif item != due:
                    self.command("playlist-play-index", due)
                    time.sleep(0.3)
                else:
                    time.sleep(0.1 if left < 0.8 else 0.3)
                continue

            e = self.drift(starts, period)
            if e is None:
                if time.monotonic() - loaded_at > 15:
                    raise OSError("video does not play")
                time.sleep(0.2)
                continue
            loaded_at = time.monotonic()
            self.error, self.message = e, "playing"
            if jumped_at and time.monotonic() - jumped_at > 1.5:
                # First look after a jump: remember how much we missed by.
                if abs(e) < 3:
                    lead = min(3.0, max(0.0, lead + e))
                jumped_at = None
            if jumped_at is None:
                if abs(e) > HARD_SEEK:
                    self.command("set_property", "speed", 1.0)
                    target = (self.link.now() - self.epoch + lead) % period
                    if target >= total:
                        time.sleep(0.1)
                        continue
                    self.command("set_property", "pause", False)
                    due = bisect.bisect_right(starts, target) - 1
                    if due != self.command("get_property", "playlist-pos"):
                        self.command("playlist-play-index", due)
                        time.sleep(0.5)
                        continue
                    self.command("seek", target - starts[due], "absolute+exact")
                    jumped_at = time.monotonic()
                else:
                    nudge = 0 if abs(e) < DEADBAND else max(-MAX_NUDGE, min(MAX_NUDGE, e * 0.4))
                    self.command("set_property", "speed", 1.0 + nudge)
            time.sleep(0.3)


class Node:
    """Keeps this Pi in line with what the master says."""

    def __init__(self):
        self.link = Link()
        self.cache = DATA / "last-state.json"
        self.state = load_json(self.cache)      # the master sends it again
        if "token" not in CFG:
            save_config(token=secrets.token_hex(16))    # to be recognised before we have the key
        self.players = [Player(i, self.link) for i in range(len(CFG["outputs"][:2]))]
        if self.state:
            self.apply_settings(self.state)
        quiet = DATA / "quiet-start"    # left by an automatic reboot
        if quiet.exists():
            quiet.unlink()
            for p in self.players:
                p.card_end = 0      # nobody is there to read the startup information
        for p in self.players:
            threading.Thread(target=p.run, daemon=True).start()
        self.problem = ""
        self.job = ""           # progress while becoming the master
        self.notice = ""        # something that went wrong and stays that way
        self.waiting = False    # for approval on the dashboard
        self.backup = None      # [videos copied, videos in total]
        self.health, self.health_at = None, -99
        self.rebooted = load_json(DATA / "rebooted.json")      # the last automatic reboot
        self.tried = load_json(DATA / "updated.json")
        if self.tried and self.tried != VERSION and (HERE / "pisync.py.bad").exists():
            self.notice = "The update did not work, so the old version is back."
        self.online = None      # does the master answer?
        self.last_clock = -99
        self.changed = threading.Event()
        threading.Thread(target=self.content_loop, daemon=True).start()
        threading.Thread(target=self.plan_loop, daemon=True).start()

    def apply_settings(self, state):
        if not IS_MASTER:       # there it is set already, and this state may be a moment old
            set_zone(state.get("timezone"))     # for when the master can't tell the time
        mine = state.get("pis", {}).get(CFG["name"], {})
        for p in self.players:
            p.hwdec, p.epoch = state["hwdec"], state["epoch"]
            p.enabled = p.index not in mine.get("off", [])
            p.rotate = (mine.get("rotate") or [0, 0])[p.index]
            p.label = mine.get("label", "")

    def refs(self, state, index):
        """Everything a screen may have to play: its own choice and the schedule."""
        pair = state["screens"].get(CFG["name"]) or [None, None]
        planned = [r["play"] for r in state.get("schedule", [])
                   if not r["screens"] or [CFG["name"], index] in r["screens"]]
        return [r for r in [pair[index], *planned] if r and r != OFF]

    def items(self, state, ref):
        """The videos and photos behind a name or playlist, as (name, seconds, info)."""
        if ref.startswith("playlist:"):
            items = state.get("playlists", {}).get(ref[9:], {}).get("items", [])
        else:
            items = [{"file": ref, "seconds": 10}]
        out = []
        for i in items:
            info = state["files"].get(i["file"])
            if info and (info["duration"] or info.get("image") and info["width"]):
                out.append((i["file"], info["duration"] or i["seconds"], info))
        return out

    def plan_loop(self):
        """Tells the players what to show now."""
        while True:
            try:
                if self.state:
                    self.plan(self.state)
                    self.reboot_on_time(self.state)
            except Exception as e:
                log("cannot plan:", repr(e))
            time.sleep(0.5)

    def reboot_on_time(self, state):
        """Every Pi does this by itself, so it also works without the master."""
        reboot = state.get("reboot") or {"days": []}
        now = time.gmtime(self.link.wall_time())
        if now.tm_wday not in reboot["days"] or time.strftime("%H:%M", now) != reboot["time"]:
            return
        if self.job or IS_MASTER and Handler.master.moving:
            return      # a reboot would break off the move to another master
        # A Pi has no clock battery, so after the reboot it may be a bit earlier again.
        moment = time.strftime("%Y-%m-%d %H:%M", now)
        if moment != self.rebooted:
            save_json(DATA / "rebooted.json", moment)
            self.rebooted = moment
            (DATA / "quiet-start").touch()
            self.execute({"do": "reboot"})

    def longest(self, state, now):
        """Seconds of the longest video or playlist that any screen plays now. Every
        Pi works this out by itself, from the same state and the same clock."""
        out = 0
        for node, pair in state["screens"].items():
            off = state.get("pis", {}).get(node, {}).get("off", [])
            for index in {0, 1} - set(off):
                ref = scheduled(state.get("schedule", []), node, index, now) or pair[index]
                items = self.items(state, ref) if ref and ref != OFF else []
                if len(items) > 1 or items and not items[0][2].get("image"):
                    out = max(out, sum(seconds for _, seconds, _ in items))
        return out

    def plan(self, state):
        now = self.link.wall_time()
        wait = state.get("wait", "")
        cycle = self.longest(state, now) if wait else 0
        for p in self.players:
            ref = scheduled(state.get("schedule", []), CFG["name"], p.index, now)
            if ref is None:
                ref = (state["screens"].get(CFG["name"]) or [None, None])[p.index]
            items = self.items(state, ref) if ref and ref != OFF else []
            paths = [self.local(name, info) for name, _, info in items]
            if all(path.exists() for path in paths):    # else keep showing the old one
                p.wanted = tuple((str(path), seconds, bool(info.get("image")), info["id"])
                                 for path, (_, seconds, info) in zip(paths, items)) or None
            p.off = ref == OFF
            p.wait, p.cycle = wait, cycle

    def local(self, name, info):
        return MEDIA / name if IS_MASTER else CACHE / f"{info['id']}-{name}"

    def info(self):
        return {"name": CFG["name"], "role": CFG["role"], "master": CFG["master"],
                "address": self.link.address, "port": CFG["port"], "online": bool(self.online),
                "waiting": self.waiting, "problem": self.job or self.problem or self.notice}

    def setup(self, role, hosts, key=None, now=False):
        """Changes the role of this Pi, asked by a person or by a master."""
        if role == "alone":
            if IS_MASTER:
                raise ValueError("This Pi is already a master.")
            if not now and not self.waiting and find_master([self.link.host]):
                # The master asks us again, and then takes us off its dashboard.
                ask(self.link.host, "PUT", "/api/split", {"node": CFG["name"]}, timeout=60, key=CFG.get("key"))
            else:
                self.become_alone()
            return
        if role == "master":
            if IS_MASTER:
                return
            if not self.waiting and find_master([self.link.host]):  # move everything over properly
                ask(self.link.host, "PUT", "/api/promote", {"node": CFG["name"]}, key=CFG.get("key"))
            else:
                self.become_master(online=False)
            return
        if role != "slave":
            raise ValueError("bad role")
        if self.job:
            raise ValueError("This Pi is becoming the master.")
        if IS_MASTER:
            Handler.master.check_not_moving()
        hosts = [clean_host(h) for h in hosts if h]
        host = find_master(hosts)
        if not host:
            raise ValueError(f"No other pisync master answered at {' or '.join(hosts)}.")
        if key or not IS_MASTER:
            save_config(key=str(key or ""))     # without one, we join as a new Pi
        if IS_MASTER:
            save_config(role="slave", master=host)      # our own videos stay in MEDIA
            self.restart_soon()
        else:
            self.follow(host)

    def follow(self, host):
        log("the master is now", host)
        save_config(master=host)
        self.link.host = host
        self.link.address, self.last_clock = None, -99

    def become_master(self, online):
        """Collects all videos and settings, then restarts as master. When the old
        master is gone, it makes do with what this Pi has."""
        if self.job:
            raise ValueError("This Pi is already becoming the master.")
        self.job = "Becoming the master"
        try:
            state = self.state
            if online:
                state = ask(self.link.host, "GET", "/api/handover", key=CFG.get("key"))
            if state and state.get("backup") == CFG["name"]:
                # A master needs another Pi for that. The old one has everything already.
                state["backup"] = ask(self.link.host, "GET", "/api/node")["name"] if online else None
            files = state["files"] if state else {}
            todo = [(n, f, CACHE / f"{f['id']}-{n}") for n, f in files.items()
                    if not (MEDIA / n).exists() or file_id(MEDIA / n) != f["id"]]
            if online and sum(f["size"] for _, f, copy in todo if not copy.exists()) \
                    > shutil.disk_usage(MEDIA).free - SPARE:
                raise ValueError("not enough space for all videos")
            for i, (name, info, copy) in enumerate(todo, 1):
                self.job = f"Becoming the master, copying video {i} of {len(todo)}"
                if copy.exists():
                    tmp = MEDIA / f".link-{name}"
                    tmp.unlink(missing_ok=True)
                    os.link(copy, tmp)
                    tmp.replace(MEDIA / name)
                elif online:
                    self.link.download(name, info, MEDIA / name)
            if state:
                save_json(DATA / "settings.json", {k: v for k, v in state.items()
                                                    if k not in ("epoch", "files", "version")})
            save_config(role="master", master="127.0.0.1")
            self.restart_soon()
        except Exception:
            self.job = ""
            raise

    def become_alone(self):
        """Leaves the group and restarts as master of a new one, with what this Pi plays."""
        if self.job:
            raise ValueError("This Pi is already becoming a master.")
        self.job = "Becoming its own master"
        try:
            state, me = self.state, CFG["name"]
            if state:
                for name, info in state["files"].items():
                    copy = CACHE / f"{info['id']}-{name}"
                    if copy.exists():
                        tmp = MEDIA / f".link-{name}"
                        tmp.unlink(missing_ok=True)
                        os.link(copy, tmp)
                        tmp.replace(MEDIA / name)
                refs = {r for i in (0, 1) for r in self.refs(state, i)}
                rules = [{**r, "screens": [x for x in r["screens"] if x[0] == me]}
                         for r in state.get("schedule", []) if not r["screens"] or any(x[0] == me for x in r["screens"])]
                settings = {k: state[k] for k in ("hwdec", "timezone", "wait", "reboot", "auth") if k in state}
                # Without a key, as the new master makes its own.
                save_json(DATA / "settings.json", {
                    **settings, "schedule": rules,
                    "screens": {n: v for n, v in state["screens"].items() if n == me},
                    "pis": {n: v for n, v in state["pis"].items() if n == me},
                    "playlists": {i: p for i, p in state.get("playlists", {}).items() if f"playlist:{i}" in refs}})
            save_config(role="master", master="127.0.0.1")
            self.restart_soon()
        except Exception:
            self.job = ""
            raise

    def restart_soon(self):
        """Stops the program after the current answer is sent. start.sh starts it again."""
        def stop():
            for p in self.players:
                if p.proc:
                    p.proc.kill()
            os._exit(0)
        threading.Timer(0.5, stop).start()

    def preview(self, index):
        return self.players[index].preview() if 0 <= index < len(self.players) else None

    def execute(self, command):
        do = command["do"]
        log("asked to", do)
        if do == "identify":
            for p in self.players:
                # A screen that is off needs some time to come on.
                p.identify_until = time.monotonic() + (30 if p.off else 20)
        elif do in ("reboot", "shutdown"):
            threading.Timer(command.get("wait", 0), self.power, [do]).start()

    def power(self, do):
        try:
            subprocess.run(["sudo", "-n", "/usr/bin/systemctl", {"shutdown": "poweroff"}.get(do, do)],
                           capture_output=True, text=True, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError) as e:
            log(do, "failed:", getattr(e, "stderr", None) or repr(e))
            (DATA / "quiet-start").unlink(missing_ok=True)      # the next start is not ours
            self.notice = f"Could not {do.replace('shutdown', 'shut down')}. Run install.sh on this Pi again."

    def update(self, version):
        """Installs the version of the master."""
        self.tried = version        # only once
        try:
            files = ask(self.link.host, "GET", "/api/app", timeout=30, key=CFG.get("key"))
            log("updating to", install_app(files))
            self.restart_soon()
        except Exception as e:
            log("update failed:", repr(e))
            self.notice = f"The update failed: {e}"

    def status(self):
        if time.monotonic() - self.health_at > 10:
            self.health, self.health_at = health(), time.monotonic()
        return {"name": CFG["name"], "problem": self.job or self.problem or self.notice, "rtt": self.link.rtt,
                "version": VERSION, "health": self.health, "backup": self.backup,
                "screens": [{"output": p.output, "message": p.message, "error": p.error,
                             "connected": p.connected, **self.now_playing(p)} for p in self.players]}

    def now_playing(self, player):
        wanted, item = player.wanted, player.item
        if not wanted or player.off or not player.enabled:
            return {"file": None, "item": None, "items": None}
        item = min(item or 0, len(wanted) - 1)
        name = Path(wanted[item][0]).name
        return {"file": name if IS_MASTER else name.split("-", 2)[2], "item": item + 1, "items": len(wanted)}

    def content_loop(self):
        """Downloads what this Pi needs, and removes the rest."""
        while True:
            self.changed.wait(10)
            self.changed.clear()
            state = self.state
            if state and self.online and not IS_MASTER and not self.job:
                try:
                    self.problem = self.fetch(state)
                except Exception as e:
                    log("cannot fetch:", repr(e))
                    self.problem = str(e)

    def fetch(self, state):
        files = state["files"]
        refs = [r for p in self.players if p.enabled for r in self.refs(state, p.index)]
        needed = dict.fromkeys(name for r in refs for name, _, _ in self.items(state, r))
        backup = state.get("backup") == CFG["name"]
        everything = {n: f for n, f in files.items() if f["duration"] or f.get("image")}
        paths = {n: self.local(n, files[n]) for n in (*needed, *(everything if backup else ()))}
        keep = {*paths.values(), *(Path(i[0]) for p in self.players for i in p.wanted or ())}
        # This may be the only copy left, for example when the master was replaced. So only
        # remove what the master still has, or what was deleted there.
        safe = {f["id"] for f in files.values()} | set(state.get("deleted", []))
        for p in CACHE.iterdir():
            if p not in keep and (p.name.startswith(".") or "-".join(p.name.split("-")[:2]) in safe):
                p.unlink()

        problem = ""
        for name, path in paths.items():
            if self.job or self.changed.is_set():
                break       # something changed, look again
            if path.exists():
                continue
            info = files[name]
            try:
                old = MEDIA / name      # from when this Pi was the master
                if old.exists() and file_id(old) == info["id"]:
                    os.link(old, path)
                    continue
                if name in needed:
                    self.problem = f"downloading {name}"
                if info["size"] > shutil.disk_usage(CACHE).free - SPARE:
                    raise OSError("not enough space on this Pi")
                self.link.download(name, info, path)
            except Exception as e:
                problem = problem or f"{name}: {e}"
                if not self.online:
                    break
            finally:
                self.backup = self.count(paths) if backup else None
        self.backup = self.count(paths) if backup else None
        return problem

    def count(self, paths):
        return [sum(p.exists() for p in paths.values()), len(paths)]

    def run(self):
        self.changed.set()
        while True:
            try:
                if time.monotonic() - self.last_clock > 10:
                    try:
                        self.link.sync_clock()
                    except KeyError:
                        pass        # not a master any more, the report says where to go
                    self.last_clock = time.monotonic()
                state = self.link.report(self.status())
                if "moved" in state:
                    host = find_master(state["moved"])
                    if not host:
                        raise OSError(f"{self.link.host} is not a master")
                    self.follow(host)
                    continue
                self.waiting = state.get("waiting", False)
                for p in self.players:
                    p.waiting = self.waiting
                if self.waiting:
                    self.online = False
                    time.sleep(2)
                    continue
                for command in state.pop("commands", []):
                    self.execute(command)
                if not IS_MASTER and state.get("key") and state["key"] != CFG.get("key"):
                    save_config(key=state["key"])
                if self.online is not True:
                    self.changed.set()
                if state != self.state:
                    if not self.state or state["epoch"] != self.state["epoch"]:
                        self.link.sync_clock()     # master may have rebooted
                    self.state = state
                    save_json(self.cache, state)
                    self.apply_settings(state)
                    self.changed.set()
                if (not IS_MASTER and state.get("auth") and not self.job
                        and state.get("version", VERSION) not in (VERSION, self.tried)):
                    self.update(state["version"])
                if self.online is not True:
                    log("connected to master")
                self.online = True
            except Exception as e:
                self.last_clock = -99
                if self.online is not False:
                    log("master not reachable, carrying on without it:", repr(e))
                self.online = False
            time.sleep(2)


def forget_old_version():
    """This version works, so later crashes have another cause."""
    for name in ("pisync.py.old", "index.html.old"):
        try:
            (HERE / name).unlink(missing_ok=True)
        except OSError:
            pass


def reset_password():
    path = DATA / "settings.json"
    if not IS_MASTER or not path.exists():
        sys.exit("Run this on the master.")
    save_json(path, {**json.loads(path.read_text()), "auth": None})
    print("The password is removed. Reboot this Pi now: sudo reboot")


def main():
    if RESET_PASSWORD:
        return reset_password()
    for p in (*MEDIA.glob(".*"), *DATA.glob(".package-*")):
        if p.name.startswith((".upload-", ".link-", ".package-", ".dl-")):
            p.unlink()      # cut off halfway, for example by a power cut
    if IS_MASTER:
        Handler.master = Master()
        for p in CACHE.iterdir():       # from when this Pi was a slave
            p.unlink()
    else:
        for p in MEDIA.iterdir():       # older versions kept a slave's copies here
            if re.match(r"[0-9a-f]{16}-[0-9a-f]+-", p.name):
                p.replace(CACHE / p.name)
    old = threading.Timer(120, forget_old_version)
    old.daemon = True
    old.start()
    Handler.node = Node()
    server = ThreadingHTTPServer(("", CFG["port"]), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"{CFG['role']}, web page on http://{CFG['name']}.local:{CFG['port']}")
    Handler.node.run()


if __name__ == "__main__":
    main()
