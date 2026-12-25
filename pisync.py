#!/usr/bin/env python3
"""pisync - synced video playback on several Raspberry Pis, one or two screens each.

The same program runs on every Pi. The master also runs the web page, stores
the videos and is the reference clock. Only the Python standard library is used.
"""
import http.client
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = Path(sys.argv[1] if len(sys.argv) > 1 else "~/pisync-data/config.json").expanduser()
CFG = {
    "role": "master",              # "master" or "slave"
    "master": "127.0.0.1",         # address of the master (slaves only)
    "port": 8080,
    "name": socket.gethostname(),  # must be different on every Pi
    "outputs": ["HDMI-A-1", "HDMI-A-2"],   # ports without a screen are skipped
    "mpv_args": [],                # extra mpv options for this Pi only
}
CFG.update(json.loads(CONFIG.read_text()))
DATA = CONFIG.parent
MEDIA = DATA / "media"
MEDIA.mkdir(parents=True, exist_ok=True)
IS_MASTER = CFG["role"] == "master"

HARD_SEEK = 0.5    # further off than this (seconds): jump
DEADBAND = 0.02    # closer than this: leave it alone
MAX_NUDGE = 0.05   # correct small errors by at most 5% speed


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def save_json(path, value):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2))
    tmp.replace(path)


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


# ---------------------------------------------------------------- master ---

class Master:
    """Owns the videos, the screen assignments and the clock."""

    def __init__(self):
        self.lock = threading.RLock()
        self.path = DATA / "settings.json"
        self.settings = {"screens": {}, "pis": {}, "hwdec": "v4l2m2m-copy"}
        if self.path.exists():
            self.settings.update(json.loads(self.path.read_text()))
        self.epoch = 0.0
        self.nodes = {}
        self.probed = {}

    def files(self):
        out = {}
        for p in sorted(MEDIA.iterdir()):
            if p.name.startswith(".") or not p.is_file():
                continue
            st = p.stat()
            fid = f"{st.st_mtime_ns:x}-{st.st_size:x}"
            if self.probed.get(p.name, {}).get("id") != fid:
                self.probed[p.name] = {"id": fid, "size": st.st_size, **probe(p)}
            out[p.name] = self.probed[p.name]
        return out

    def state(self):
        with self.lock:
            return {**self.settings, "epoch": self.epoch, "files": self.files()}

    def overview(self):
        with self.lock:
            now = time.monotonic()
            nodes = {n: {"online": False, "screens": []}
                     for n in [*self.settings["screens"], *self.settings["pis"]]}
            for n, v in self.nodes.items():
                nodes[n] = {**v["status"], "online": now - v["seen"] < 8}
            free = shutil.disk_usage(MEDIA).free
            return {**self.state(), "nodes": nodes, "master": CFG["name"], "free": free}

    def report(self, status):
        with self.lock:
            self.nodes[str(status["name"])] = {"seen": time.monotonic(), "status": status}
        return self.state()

    def assign(self, node, index, name):
        with self.lock:
            if name and name not in self.files():
                raise ValueError("unknown video")
            pair = self.settings["screens"].setdefault(node, [None, None])
            pair[index] = name or None
            save_json(self.path, self.settings)

    def configure_pi(self, node, label, off):
        """label is the name shown on the web page, off the ports that stay unused."""
        off = sorted({int(i) for i in off})
        if not set(off) <= {0, 1}:
            raise ValueError("bad screen")
        with self.lock:
            self.settings["pis"][node] = {"label": str(label).strip()[:40], "off": off}
            save_json(self.path, self.settings)

    def configure(self, hwdec):
        if not re.fullmatch(r"[a-z0-9,-]{1,60}", hwdec):
            raise ValueError("bad decoding setting")
        with self.lock:
            self.settings["hwdec"] = hwdec
            save_json(self.path, self.settings)

    def delete(self, name):
        with self.lock:
            (MEDIA / clean_name(name)).unlink()
            for pair in self.settings["screens"].values():
                pair[:] = [None if f == name else f for f in pair]
            save_json(self.path, self.settings)

    def forget(self, node):
        with self.lock:
            self.nodes.pop(node, None)
            self.settings["screens"].pop(node, None)
            self.settings["pis"].pop(node, None)
            save_json(self.path, self.settings)

    def restart(self):
        with self.lock:
            self.epoch = time.monotonic() + 1


def probe(path):
    try:
        info = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json", "-show_entries",
             "stream=codec_name,width,height,avg_frame_rate:format=duration", str(path)],
            capture_output=True, timeout=30, check=True).stdout)
        s = info["streams"][0]
        num, den = map(int, s["avg_frame_rate"].split("/"))
        return {"duration": float(info["format"]["duration"]), "codec": s["codec_name"],
                "width": s["width"], "height": s["height"], "fps": round(num / den, 2)}
    except Exception as e:
        log("cannot read", path.name, repr(e))
        return {"duration": 0, "codec": "unreadable", "width": 0, "height": 0, "fps": 0}


def clean_name(name):
    name = re.sub(r"[^\w .()-]", "_", os.path.basename(name)).strip().lstrip(".")
    if not name:
        raise ValueError("bad file name")
    return name


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 60
    master = None

    def log_message(self, *args):
        pass

    def reply(self, body, ctype="application/json", code=200):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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
        elif path == "/api/time":
            self.reply({"t": time.monotonic()})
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

    def put(self):
        url = urllib.parse.urlsplit(self.path)
        size = int(self.headers["Content-Length"])
        if url.path == "/api/upload":
            return self.upload(urllib.parse.parse_qs(url.query)["name"][0], size)
        if size > 100_000:
            raise ValueError("request too large")
        body = json.loads(self.rfile.read(size) or b"{}")
        if url.path == "/api/report":
            return self.reply(self.master.report(body))
        if url.path == "/api/assign":
            index = int(body["index"])
            if index not in (0, 1):
                raise ValueError("bad screen")
            self.master.assign(str(body["node"]), index, body["file"])
        elif url.path == "/api/pi":
            self.master.configure_pi(str(body["node"]), body["label"], body["off"])
        elif url.path == "/api/settings":
            self.master.configure(str(body["hwdec"]))
        elif url.path == "/api/delete":
            self.master.delete(body["name"])
        elif url.path == "/api/forget":
            self.master.forget(body["node"])
        elif url.path == "/api/restart":
            self.master.restart()
        else:
            return self.reply({"error": "not found"}, code=404)
        self.reply({"ok": True})

    def upload(self, name, size):
        name = clean_name(name)
        if size > shutil.disk_usage(MEDIA).free - 500_000_000:
            raise ValueError("not enough space on the master")
        tmp = MEDIA / f".upload-{threading.get_ident()}"
        try:
            with open(tmp, "wb") as f:
                copy_exactly(self.rfile, f, size)
            if not probe(tmp)["duration"]:
                raise ValueError("this is not a playable video")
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


# ------------------------------------------------------------ every node ---

class Link:
    """Talks to the master and tracks the difference between both clocks."""

    def __init__(self):
        self.host = "127.0.0.1" if IS_MASTER else CFG["master"]
        self.offset = 0.0 if IS_MASTER else None
        self.rtt = 0.0

    def connect(self):
        return http.client.HTTPConnection(self.host, CFG["port"], timeout=5)

    def report(self, status):
        c = self.connect()
        try:
            c.request("PUT", "/api/report", json.dumps(status))
            r = c.getresponse()
            body = r.read()
            if r.status != 200:
                raise OSError(f"master answered {r.status}")
            return json.loads(body)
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
                t = json.loads(c.getresponse().read())["t"]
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

    def download(self, name, info, dest):
        tmp = dest.with_name(".dl-" + dest.name)
        c = self.connect()
        try:
            c.request("GET", "/media/" + urllib.parse.quote(name))
            r = c.getresponse()
            if r.status != 200 or int(r.headers["Content-Length"]) != info["size"]:
                raise OSError("video changed or is missing on the master")
            with open(tmp, "wb") as f:
                copy_exactly(r, f, info["size"])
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
        self.wanted = None      # (path, duration)
        self.hwdec = "v4l2m2m-copy"
        self.epoch = 0.0
        self.error = None       # seconds away from where we should be
        self.message = "no video"
        self.enabled = True     # can be turned off on the web page
        self.connected = False
        self.seen = -99         # when a screen was last connected

    def blocked(self):
        """Why this port can't be used now, or None. Without its own screen,
        mpv would open on top of the video on the other one."""
        now = time.monotonic()
        if connected(self.output):
            self.seen = now
        self.connected = now - self.seen < 1    # ignore very short dropouts
        if not self.enabled:
            return "turned off"
        return None if self.connected else "no screen connected"

    def start(self):
        self.stop()
        Path(self.sock_path).unlink(missing_ok=True)
        self.proc = subprocess.Popen(
            ["mpv", "--no-config", "--idle=yes", "--force-window=yes", "--no-audio",
             "--loop-file=inf", "--fs", f"--fs-screen-name={self.output}",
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

    def command(self, *args):
        self.sock.sendall(json.dumps({"command": args, "request_id": 1}).encode() + b"\n")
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

    def drift(self, duration):
        """How far we are behind (+) or ahead (-). Median, as mpv reports whole frames."""
        samples = []
        for _ in range(7):
            pos = self.command("get_property", "time-pos")
            if pos is not None:
                e = (self.link.now() - self.epoch - pos) % duration
                samples.append(e - duration if e > duration / 2 else e)
            time.sleep(0.015)
        return statistics.median(samples) if samples else None

    def run(self):
        waited = False
        while True:
            try:
                reason = self.blocked()
                if reason:
                    self.stop()
                    self.message, self.error, waited = reason, None, True
                    time.sleep(1)
                    continue
                if waited:
                    waited = False
                    time.sleep(2)       # give the desktop time to add the new screen
                self.start()
                self.loop()
                waited = True           # the screen was unplugged or turned off
            except Exception as e:
                self.message, self.error = str(e), None
                log(self.output, repr(e))
                time.sleep(2)

    def loop(self):
        loaded = hwdec = None
        lead = 0.2              # how long a jump takes; learned from earlier jumps
        jumped_at = None
        loaded_at = 0
        while not self.blocked():
            wanted = self.wanted
            if self.hwdec != hwdec:
                hwdec = self.hwdec
                self.command("set_property", "hwdec", hwdec)
            if wanted != loaded:
                loaded, jumped_at, self.error = wanted, None, None
                loaded_at = time.monotonic()
                self.command("set_property", "speed", 1.0)
                self.command(*(["loadfile", wanted[0]] if wanted else ["stop"]))
                self.message = "loading" if wanted else "no video"
                time.sleep(0.5)
                continue
            if not wanted:
                if self.command("get_property", "idle-active") is None:
                    raise OSError("mpv is not answering")
                time.sleep(0.5)
                continue

            path, duration = wanted
            e = self.drift(duration)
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
                    target = (self.link.now() - self.epoch + lead) % duration
                    self.command("seek", target, "absolute+exact")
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
        self.state = json.loads(self.cache.read_text()) if self.cache.exists() else None
        self.players = [Player(i, self.link) for i in range(len(CFG["outputs"][:2]))]
        if self.state:
            self.apply_settings(self.state)
        for p in self.players:
            threading.Thread(target=p.run, daemon=True).start()
        self.problem = ""
        self.changed = threading.Event()
        threading.Thread(target=self.content_loop, daemon=True).start()

    def apply_settings(self, state):
        off = state.get("pis", {}).get(CFG["name"], {}).get("off", [])
        for p in self.players:
            p.hwdec, p.epoch, p.enabled = state["hwdec"], state["epoch"], p.index not in off

    def local(self, name, info):
        return MEDIA / name if IS_MASTER else MEDIA / f"{info['id']}-{name}"

    def status(self):
        return {"name": CFG["name"], "problem": self.problem, "rtt": self.link.rtt,
                "screens": [{"output": p.output, "message": p.message, "error": p.error,
                             "connected": p.connected, "file": self.name_of(p)} for p in self.players]}

    def name_of(self, player):
        w = player.wanted
        return None if not w else Path(w[0]).name if IS_MASTER else Path(w[0]).name.split("-", 2)[2]

    def content_loop(self):
        """Downloads what is missing, then hands it to the players."""
        while True:
            self.changed.wait(10)
            self.changed.clear()
            state = self.state
            if not state:
                continue
            problem, keep = "", set()
            pair = state["screens"].get(CFG["name"]) or [None, None]
            for player, name in zip(self.players, pair):
                info = state["files"].get(name) if name and player.enabled else None
                if not info or not info["duration"]:
                    player.wanted = None
                    continue
                path = self.local(name, info)
                keep.add(path)
                try:
                    if not path.exists():
                        self.problem = f"downloading {name}"
                        self.link.download(name, info, path)
                    player.wanted = (str(path), info["duration"])
                except Exception as e:
                    problem = f"{name}: {e}"
                    if player.wanted:
                        keep.add(Path(player.wanted[0]))   # keep showing the old one
            self.problem = problem
            if not IS_MASTER and not problem:
                for p in MEDIA.iterdir():
                    if p not in keep:
                        p.unlink()

    def run(self):
        last_clock, online = -99, None
        self.changed.set()
        while True:
            try:
                if time.monotonic() - last_clock > 10:
                    self.link.sync_clock()
                    last_clock = time.monotonic()
                state = self.link.report(self.status())
                if state != self.state:
                    if not self.state or state["epoch"] != self.state["epoch"]:
                        self.link.sync_clock()     # master may have rebooted
                    self.state = state
                    save_json(self.cache, state)
                    self.apply_settings(state)
                    self.changed.set()
                if online is not True:
                    log("connected to master")
                online = True
            except Exception as e:
                last_clock = -99
                if online is not False:
                    log("master not reachable, carrying on without it:", repr(e))
                online = False
            time.sleep(2)


def main():
    if IS_MASTER:
        Handler.master = Master()
        server = ThreadingHTTPServer(("", CFG["port"]), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log(f"web page on http://{CFG['name']}.local:{CFG['port']}")
    Node().run()


if __name__ == "__main__":
    main()
