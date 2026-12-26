#!/usr/bin/env python3
# Copyright (C) 2026 Dynexs
# SPDX-License-Identifier: AGPL-3.0-only
"""Converts videos for pisync: H.264, 1080p, 30 fps, no sound, all the same length.

Window:        python pisync_convert.py
Command line:  python pisync_convert.py a.mov b.mp4 --length shortest --send pi-master.local

Needs Python 3.9+ and ffmpeg (which includes ffprobe).
"""
import argparse
import getpass
import http.client
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

FPS = 30
PORT = 8080
FILTERS = {
    "bars": "scale=1920:1080:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            "pad=1920:1080:(ow-iw)/2:(oh-ih)/2",
    "crop": "scale=1920:1080:force_original_aspect_ratio=increase:force_divisible_by=2,"
            "crop=1920:1080",
}
NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}


def check_ffmpeg():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError(
            "ffmpeg was not found. Install it, then open a new terminal and try again:\n"
            "  Windows:  winget install Gyan.FFmpeg\n"
            "  Mac:      brew install ffmpeg\n"
            "  Linux:    sudo apt install ffmpeg")


def duration(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json",
         "-show_entries", "stream=codec_type:format=duration", str(path)],
        capture_output=True, text=True, **NO_WINDOW)
    try:
        info = json.loads(r.stdout)
        assert info["streams"]
        return float(info["format"]["duration"])
    except (ValueError, KeyError, AssertionError):
        raise RuntimeError(f"{path.name} is not a readable video") from None


def pick_length(durations, length):
    """length is 'shortest', 'longest' or a number of seconds. Returns frames."""
    if length == "shortest":
        frames = int(min(durations) * FPS + 0.01)
    elif length == "longest":
        frames = round(max(durations) * FPS)
    else:
        try:
            frames = round(float(str(length).replace(",", ".")) * FPS)
        except (ValueError, OverflowError):
            raise RuntimeError("Length must be shortest, longest or a number of seconds") from None
    if frames < FPS:
        raise RuntimeError("The videos must be at least 1 second long")
    return frames


def convert(src, dst, frames, fit, progress):
    tmp = dst.with_name(dst.stem + ".part.mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin",
           "-stream_loop", "-1", "-i", str(src),       # repeats videos that are too short
           "-map", "0:v:0", "-an", "-sn", "-dn",
           "-vf", f"{FILTERS[fit]},setsar=1,fps={FPS}", "-frames:v", str(frames),
           "-c:v", "libx264", "-preset", "medium", "-profile:v", "high", "-level", "4.1",
           "-pix_fmt", "yuv420p", "-b:v", "10M", "-maxrate", "12M", "-bufsize", "20M",
           "-g", str(FPS), "-movflags", "+faststart", "-progress", "pipe:1", str(tmp)]
    try:
        # Errors go to the same pipe, so a full second pipe can never block ffmpeg.
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors="replace", **NO_WINDOW)
        messages = []
        try:
            for line in p.stdout:
                key, _, value = line.strip().partition("=")
                if key == "frame" and value.strip().isdigit():
                    progress(min(1.0, int(value) / frames))
                elif " " in key:
                    messages.append(line.strip())
        finally:
            if p.poll() is None and sys.exc_info()[0]:
                p.kill()
            p.wait()
        if p.returncode:
            raise RuntimeError(f"{src.name}: " + ("\n".join(messages[-3:]) or "ffmpeg failed"))
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def connect(master, timeout):
    host, _, port = master.strip().removeprefix("http://").rstrip("/").partition(":")
    return http.client.HTTPConnection(host, int(port or PORT), timeout=timeout)


def check_master(master, password):
    """Finds out before the work starts whether the master will accept the videos."""
    c = connect(master, 10)
    try:
        c.request("GET", "/api/node", headers={"X-Pisync-Password": urllib.parse.quote(password)})
        info = json.loads(c.getresponse().read())
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise RuntimeError(f"No pisync master answers at {master} ({e})") from None
    finally:
        c.close()
    if info.get("role", "master") != "master":
        raise RuntimeError(f"{master} is a slave. Send the videos to the master")
    if not info.get("login", True):
        raise RuntimeError("The password of the web page is " + ("wrong" if password else "needed"))


def send(path, master, progress, password=""):
    size, done = path.stat().st_size, 0
    c = connect(master, 60)
    try:
        c.putrequest("PUT", "/api/upload?name=" + urllib.parse.quote(path.name))
        c.putheader("Content-Length", str(size))
        if password:
            c.putheader("X-Pisync-Password", urllib.parse.quote(password))
        c.endheaders()
        with open(path, "rb") as f:
            while chunk := f.read(1 << 18):
                c.send(chunk)
                done += len(chunk)
                progress(done / size)
        r = c.getresponse()
        body = r.read()
        if r.status == 401:
            raise RuntimeError("The master needs the right password of the web page")
        if r.status != 200:
            raise RuntimeError(f"The master refused {path.name}: {json.loads(body).get('error')}")
    except OSError as e:
        raise RuntimeError(f"Could not send {path.name} to {master}. Is the master on, "
                           f"with enough free space? ({e})") from None
    finally:
        c.close()


def run(files, out, length, fit, master, report, password=""):
    """report(text, fraction) is called with the progress."""
    check_ffmpeg()
    files = [Path(f) for f in files]
    if not files:
        raise RuntimeError("Choose at least one video")
    if master:
        check_master(master, password)
    report("Reading videos", 0)
    frames = pick_length([duration(f) for f in files], length)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    sources = {f.resolve() for f in files}
    results = []
    for i, src in enumerate(files, 1):
        dst, n = out / f"{src.stem}.mp4", 2
        while dst in results or dst.resolve() in sources:   # never overwrite an original
            dst, n = out / f"{src.stem}-{n}.mp4", n + 1
        label = f"Converting {i}/{len(files)}: {src.name}"
        convert(src, dst, frames, fit, lambda x: report(label, x))
        results.append(dst)
    lengths = [duration(r) for r in results]
    if max(lengths) - min(lengths) > 0.001:
        raise RuntimeError("The converted videos do not have the same length")
    if master:
        for i, path in enumerate(results, 1):
            label = f"Sending {i}/{len(results)}: {path.name}"
            send(path, master, lambda x: report(label, x), password)
    where = f" and sent to {master}" if master else ""
    report(f"Done: {len(results)} video(s), {frames / FPS:.2f} s each{where}", 1)


def window():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("pisync converter")
    root.minsize(520, 420)
    box = ttk.Frame(root, padding=16)
    box.pack(fill="both", expand=True)
    box.columnconfigure(1, weight=1)
    box.rowconfigure(1, weight=1)
    files, events = [], queue.Queue()
    out = tk.StringVar(value=str(Path.home() / "pisync-converted"))
    length = tk.StringVar(value="shortest")
    fit = tk.StringVar(value="bars")
    upload = tk.BooleanVar(value=False)
    master = tk.StringVar(value="pi-master.local")
    password = tk.StringVar()
    status = tk.StringVar(value="Add your videos to start.")

    def show():
        listing.delete(0, "end")
        for f in files:
            listing.insert("end", Path(f).name)

    def add():
        for f in filedialog.askopenfilenames(title="Choose videos", filetypes=[
                ("Videos", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.mpg *.mpeg *.wmv *.mts"),
                ("All files", "*")]):
            if f not in files:
                files.append(f)
        show()

    def remove():
        for i in reversed(listing.curselection()):
            del files[i]
        show()

    def choose_out():
        folder = filedialog.askdirectory(title="Save in")
        if folder:
            out.set(folder)

    def start():
        go.state(["disabled"])
        args = (list(files), out.get(), length.get().strip(), fit.get(),
                master.get().strip() if upload.get() else "")

        secret = password.get()

        def work():
            try:
                run(*args, lambda text, x: events.put(("progress", text, x)), secret)
                events.put(("end", None, 1))
            except Exception as e:
                events.put(("error", str(e), 0))
        threading.Thread(target=work, daemon=True).start()

    def poll():
        while not events.empty():
            kind, text, x = events.get()
            bar["value"] = x * 100
            if kind == "progress":
                status.set(text)
            else:
                go.state(["!disabled"])
            if kind == "error":
                status.set("Stopped.")
                messagebox.showerror("pisync converter", text)
        root.after(100, poll)

    buttons = ttk.Frame(box)
    buttons.grid(row=0, column=0, columnspan=3, sticky="w")
    ttk.Button(buttons, text="Add videos", command=add).pack(side="left")
    ttk.Button(buttons, text="Remove selected", command=remove).pack(side="left", padx=8)
    listing = tk.Listbox(box, selectmode="extended", height=7)
    listing.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=8)

    ttk.Label(box, text="Length").grid(row=2, column=0, sticky="w", pady=4)
    ttk.Combobox(box, textvariable=length, values=["shortest", "longest"]).grid(
        row=2, column=1, columnspan=2, sticky="ew", padx=(12, 0))
    ttk.Label(box, text="Or type seconds. Longer videos are cut, shorter ones repeat.").grid(
        row=3, column=1, columnspan=2, sticky="w", padx=(12, 0))
    ttk.Label(box, text="Not 16:9").grid(row=4, column=0, sticky="w", pady=4)
    shape = ttk.Frame(box)
    shape.grid(row=4, column=1, columnspan=2, sticky="w", padx=(12, 0))
    ttk.Radiobutton(shape, text="Black bars", variable=fit, value="bars").pack(side="left")
    ttk.Radiobutton(shape, text="Fill and crop", variable=fit, value="crop").pack(side="left", padx=12)
    ttk.Label(box, text="Save in").grid(row=5, column=0, sticky="w", pady=4)
    ttk.Entry(box, textvariable=out).grid(row=5, column=1, sticky="ew", padx=(12, 8))
    ttk.Button(box, text="Browse", command=choose_out).grid(row=5, column=2)
    ttk.Checkbutton(box, text="Send to master", variable=upload).grid(row=6, column=0, sticky="w", pady=4)
    ttk.Entry(box, textvariable=master).grid(row=6, column=1, columnspan=2, sticky="ew", padx=(12, 0))
    go = ttk.Button(box, text="Convert", command=start)
    ttk.Label(box, text="Password").grid(row=7, column=0, sticky="w", pady=4)
    ttk.Entry(box, textvariable=password, show="*").grid(row=7, column=1, sticky="ew", padx=(12, 0))
    ttk.Label(box, text="If the web page has one").grid(row=7, column=2, sticky="w", padx=(8, 0))
    go.grid(row=8, column=0, columnspan=3, sticky="ew", pady=(12, 8))
    bar = ttk.Progressbar(box, maximum=100)
    bar.grid(row=9, column=0, columnspan=3, sticky="ew")
    ttk.Label(box, textvariable=status).grid(row=10, column=0, columnspan=3, sticky="w", pady=(6, 0))
    poll()
    root.mainloop()


def main():
    if len(sys.argv) == 1:
        try:
            return window()
        except ImportError:
            sys.exit("The window needs tkinter (Linux: sudo apt install python3-tk).\n"
                     "Or use the command line: python pisync_convert.py --help")
    a = argparse.ArgumentParser(description="Convert videos for pisync.")
    a.add_argument("files", nargs="+")
    a.add_argument("--length", default="shortest", help="shortest, longest or seconds (default: shortest)")
    a.add_argument("--fit", choices=FILTERS, default="bars", help="for videos that are not 16:9")
    a.add_argument("--out", default="pisync-converted", help="folder for the results")
    a.add_argument("--send", metavar="MASTER", default="", help="also upload, e.g. pi-master.local")
    a.add_argument("--password", action="store_true", help="ask for the password of the web page first")
    o = a.parse_args()
    password = getpass.getpass("Password of the web page: ") if o.password else ""
    try:
        run(o.files, o.out, o.length, o.fit, o.send,
            lambda text, x: print(f"\r{text}  {x:4.0%}\033[K", end="\n" if x >= 1 else "", flush=True), password)
    except (RuntimeError, OSError) as e:
        sys.exit(f"\nError: {e}")
    except KeyboardInterrupt:
        sys.exit("\nStopped.")


if __name__ == "__main__":
    main()
