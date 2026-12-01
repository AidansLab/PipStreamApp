#!/usr/bin/env python3
"""
PipStream: stream a screen or window from this PC to the Pip-Boy 3000.

Install the PipStream holotape on the Pip-Boy (from pip-boy.com), open it,
then run:
    python pipstream.py

https://github.com/AidansLab/PipStreamApp

Requirements: Python 3 on Windows with pyserial, numpy and Pillow
    pip install pyserial numpy pillow

How it works:
    Each frame is captured, scaled to the chosen output size, adjusted,
    dithered to 4 grey levels and packed as 2bpp (the native format of the
    Pip-Boy screen buffer). Bands of rows are sent over the USB console as
    Pip.CURRENT.b(row, atob('...')) calls; with "send only changed rows"
    on, rows identical to the previous frame are skipped entirely.
    The device acks every line, and at most N lines are in flight.

Close the Espruino Web IDE / pip-boy.com tab first: only one program can
hold the serial port.
"""

import base64
import ctypes
import ctypes.wintypes as W
import os
import re
import sys
import threading
import time
import tkinter as tk
from fractions import Fraction
from tkinter import filedialog, messagebox, ttk

try:
    import numpy as np
    import serial
    import serial.tools.list_ports
    from PIL import Image, ImageGrab, ImageTk
except ImportError as e:
    sys.exit("Missing package (%s). Install with:\n"
             "  pip install pyserial numpy pillow" % e.name)

if sys.platform != "win32":
    sys.exit("PipStream currently supports Windows only.")

# Real pixel coordinates on high-DPI displays (must run before Tk starts).
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except OSError:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
# Where a pip-boy-3000-holotapes checkout next to this repo puts the built
# holotape (npm run build); only used as the starting folder for Install.
DIST_DIR = os.path.abspath(os.path.join(
    HERE, "..", "pip-boy-3000-holotapes", "dist", "pip-boy-3000-holotapes",
    "holotapes", "PipStream", "storage"))
DEVICE_DIR = "HOLO/PIPSTREAM"
DEVICE_APP = DEVICE_DIR + "/APP.JS"

# Output geometries: label -> (W, H, scale, X, Y). Every option fills the
# screen. 480x320 goes straight into the screen buffer; the 2x/3x sizes use
# Pip.blitImage (fast, whole-number scales only); the in-between sizes use
# h.drawImage with a fractional scale (native but per-pixel, ~0.2s/frame).
GEOMS = {
    "480x320 full screen (1x)": (480, 320, 1, 0, 0),
    "400x266 scaled x1.2 (drawImage)": (400, 266, 1.2, 0, 0),
    "360x240 scaled x1.33 (drawImage)": (360, 240, 4 / 3, 0, 0),
    "320x213 scaled x1.5 (drawImage)": (320, 213, 1.5, 0, 0),
    "240x160 doubled (2x)": (240, 160, 2, 0, 0),
    "160x106 tripled (3x)": (160, 106, 3, 0, 1),
}


def row_step(scale):
    """Smallest source-row step that lands on a whole screen row
    (5 for x1.2, 3 for x4/3, 2 for x1.5, 1 for whole numbers)."""
    return Fraction(scale).limit_denominator(10).denominator


def draws_into_buffer(geom):
    """True when the device draws into h and flips (vs blitImage to LCD)."""
    w, h, s, x, y = geom
    return (w == 480 and s == 1) or s % 1 != 0


FITS = ["Letterbox", "Crop to fill", "Stretch"]
DITHERS = ["Bayer 4x4", "Bayer 8x8", "Bayer 2x2", "Floyd-Steinberg", "None"]
LINE_SIZES = ["6144", "4608", "3072", "1536"]

# Preview colours for the 4 levels (approximate Pip-Boy green).
PREVIEW_PALETTE = [0, 0, 0, 12, 70, 22, 30, 160, 60, 90, 255, 120]


# --------------------------------------------------------------------------
# Capture sources
# --------------------------------------------------------------------------
user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi


class Source:
    def __init__(self, label, kind, rect=None, hwnd=None):
        self.label = label
        self.kind = kind    # 'desktop' | 'monitor' | 'window'
        self.rect = rect    # (l, t, r, b) for monitors
        self.hwnd = hwnd    # for windows


def list_sources():
    sources = [Source("Desktop (all screens)", "desktop")]

    monitors = []
    proc_t = ctypes.WINFUNCTYPE(W.BOOL, W.HMONITOR, W.HDC,
                                ctypes.POINTER(W.RECT), W.LPARAM)

    def on_monitor(hmon, hdc, rect, lparam):
        r = rect.contents
        monitors.append((r.left, r.top, r.right, r.bottom))
        return True

    user32.EnumDisplayMonitors(None, None, proc_t(on_monitor), 0)
    for i, (l, t, r, b) in enumerate(monitors):
        sources.append(Source("Display %d (%dx%d)" % (i + 1, r - l, b - t),
                              "monitor", rect=(l, t, r, b)))

    wins = []
    enum_t = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)

    def on_window(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if not n:
            return True
        cloaked = ctypes.c_int(0)
        dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)
        if cloaked.value:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        wins.append(Source("Window: " + buf.value[:70], "window", hwnd=hwnd))
        return True

    user32.EnumWindows(enum_t(on_window), 0)
    return sources + wins


def window_rect(hwnd):
    r = W.RECT()
    # DWMWA_EXTENDED_FRAME_BOUNDS: the visible frame without drop shadow.
    if dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r),
                                    ctypes.sizeof(r)) != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def capture(src, direct):
    """Returns an RGB PIL image of the source, or None if it is gone."""
    if src.kind == "desktop":
        return ImageGrab.grab(all_screens=True)
    if src.kind == "monitor":
        return ImageGrab.grab(bbox=src.rect, all_screens=True)
    if not user32.IsWindow(src.hwnd):
        return None
    if direct:
        return ImageGrab.grab(window=src.hwnd)
    l, t, r, b = window_rect(src.hwnd)
    if r - l < 4 or b - t < 4:
        return None
    return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True)


# --------------------------------------------------------------------------
# Image processing
# --------------------------------------------------------------------------
def bayer(n):
    m = np.array([[0]])
    while m.shape[0] < n:
        m = np.block([[4 * m, 4 * m + 2], [4 * m + 3, 4 * m + 1]])
    return (m + 0.5) / (n * n)


BAYER = {2: bayer(2), 4: bayer(4), 8: bayer(8)}
FS_PALETTE = Image.new("P", (1, 1))
FS_PALETTE.putpalette([0, 0, 0, 85, 85, 85, 170, 170, 170, 255, 255, 255]
                      + [0] * (252 * 3))


def fit_image(img, w, h, fit):
    sw, sh = img.size
    if fit == "Stretch":
        return img.resize((w, h), Image.Resampling.BILINEAR, reducing_gap=2.0)
    if fit == "Crop to fill":
        s = max(w / sw, h / sh)
    else:
        s = min(w / sw, h / sh)
    nw, nh = max(1, round(sw * s)), max(1, round(sh * s))
    im = img.resize((nw, nh), Image.Resampling.BILINEAR, reducing_gap=2.0)
    out = Image.new("RGB", (w, h))
    out.paste(im, ((w - nw) // 2, (h - nh) // 2))
    return out


def process(img, w, h, s):
    """Image -> uint8 array (h, w) of levels 0..3."""
    im = fit_image(img, w, h, s["fit"])
    g = np.asarray(im.convert("L"), dtype=np.float32)
    g = (g - 128.0) * s["contrast"] + 128.0 + s["brightness"] * 255.0
    g = np.clip(g, 0, 255)
    if s["gamma"] != 1.0:
        g = 255.0 * (g / 255.0) ** (1.0 / s["gamma"])
    if s["invert"]:
        g = 255.0 - g
    d = s["dither"]
    if d == "Floyd-Steinberg":
        q = Image.frombytes("L", (w, h), g.astype(np.uint8).tobytes()).convert(
            "RGB").quantize(
            palette=FS_PALETTE, dither=Image.Dither.FLOYDSTEINBERG)
        return np.asarray(q, dtype=np.uint8)
    v = g * (3.0 / 255.0)
    if d.startswith("Bayer"):
        m = BAYER[int(d.split()[1][0])]
        t = np.tile(m, (h // m.shape[0] + 1, w // m.shape[1] + 1))[:h, :w]
        return np.clip(np.floor(v + t), 0, 3).astype(np.uint8)
    return np.clip(np.rint(v), 0, 3).astype(np.uint8)


def pack(levels):
    """Levels (h, w) -> bytes array (h, w/4), 2bpp msb-first."""
    h, w = levels.shape
    l = levels.reshape(h, w // 4, 4)
    return (l[..., 0] << 6) | (l[..., 1] << 4) | (l[..., 2] << 2) | l[..., 3]


def make_bands(changed, gap, max_rows, step=1):
    """Row ranges [(start, end_inclusive)] covering every changed row.

    Bands start on multiples of `step` and span whole steps (except at the
    bottom), so fractionally scaled bands meet on whole screen rows."""
    rows = np.flatnonzero(changed)
    out = []
    if rows.size:
        start = last = int(rows[0])
        for r in rows[1:]:
            r = int(r)
            if r - last - 1 <= gap:
                last = r
            else:
                out.append((start, last))
                start = last = r
        out.append((start, last))
    if step > 1:
        n = len(changed)
        aligned = []
        for a, b in out:
            a, b = a // step * step, min(n - 1, (b // step + 1) * step - 1)
            if aligned and a <= aligned[-1][1] + 1:
                aligned[-1] = (aligned[-1][0], max(aligned[-1][1], b))
            else:
                aligned.append((a, b))
        out = aligned
    split = []
    for a, b in out:
        while a <= b:
            split.append((a, min(b, a + max_rows - 1)))
            a += max_rows
    return split


# --------------------------------------------------------------------------
# Device link
# --------------------------------------------------------------------------
class DeviceError(Exception):
    pass


class Device:
    def __init__(self, port):
        self.ser = serial.Serial(port, 115200, timeout=0.05, write_timeout=10)
        self.inflight = 0
        self.window = 2
        self.junk = b""
        time.sleep(0.2)
        self.ser.write(b"\x03")  # clear any half-typed console line
        time.sleep(0.3)
        self.ser.reset_input_buffer()

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def js(self, line):
        self.ser.write(b"\x10" + line.encode() + b"\n")

    def read_until(self, pattern, timeout):
        buf = b""
        end = time.time() + timeout
        rx = re.compile(pattern.encode(), re.S)
        while time.time() < end:
            chunk = self.ser.read(self.ser.in_waiting or 1)
            if chunk:
                buf += chunk
                m = rx.search(buf)
                if m:
                    return m, buf
        return None, buf

    def ask(self, expr, tag, timeout=3):
        self.js("print('%s '+(%s))" % (tag, expr))
        m, buf = self.read_until(r"%s (.*?)\r?\n" % tag, timeout)
        if not m:
            raise DeviceError("No reply from the Pip-Boy.\n%r" % buf[-200:])
        return m.group(1).decode("latin1")

    def check(self):
        """Returns None if PipStream is open and current, else a message."""
        app = self.ask("Pip.CURRENT&&Pip.CURRENT.id", "APP")
        if app.lower() != "pipstream":
            return ("The PipStream holotape is not open (current app: %s).\n"
                    "Open it on the Pip-Boy (install it from pip-boy.com)."
                    % app)
        if self.ask("typeof Pip.CURRENT.cfg", "CFG") != "function":
            return ("The PipStream on the Pip-Boy is an older build.\n"
                    "Update it from pip-boy.com, then reopen it.")
        return None

    def install(self, path):
        with open(path, "rb") as fh:
            code = fh.read()
        self.js("if(!fs.statSync('HOLO'))fs.mkdir('HOLO');"
                "if(!fs.statSync('%s'))fs.mkdir('%s')" % (DEVICE_DIR, DEVICE_DIR))
        self.js("fs.writeFileSync('%s',atob('%s'))"
                % (DEVICE_APP, base64.b64encode(code).decode()))
        size = self.ask("fs.statSync('%s').size" % DEVICE_APP, "SIZE", 10)
        if size != str(len(code)):
            raise DeviceError("Upload failed: device has %s bytes, expected %d"
                              % (size, len(code)))
        return len(code)

    def start(self, geom, defer):
        w, h, s, x, y = geom
        self.inflight = 0
        self.ser.reset_input_buffer()
        self.js("Pip.CURRENT.cfg({W:%d,H:%d,S:%r,X:%d,Y:%d,D:%d})"
                % (w, h, float(s), x, y, 1 if defer else 0))
        m, buf = self.read_until(r"READY\r?\n", 5)
        if not m:
            raise DeviceError("Pip-Boy did not start streaming:\n%s"
                              % buf.decode("latin1")[-300:])
        self.inflight -= buf[m.end():].count(b"K")

    def _read_acks(self, block):
        chunk = self.ser.read(self.ser.in_waiting or (1 if block else 0))
        if not chunk:
            return False
        self.inflight -= chunk.count(b"K")
        other = chunk.replace(b"K", b"")
        if other.strip():
            self.junk = (self.junk + other)[-600:]
            if re.search(rb"Uncaught|Error|NOMEM|Interrupted", self.junk):
                raise DeviceError("Pip-Boy reported an error:\n"
                                  + self.junk.decode("latin1").strip())
        return True

    def send(self, line):
        """Sends one acked line, waiting while the window is full."""
        deadline = time.time() + 5
        while self.inflight >= self.window:
            if not self._read_acks(True) and time.time() > deadline:
                raise DeviceError("Pip-Boy stopped answering.\n"
                                  + self.junk.decode("latin1")[-300:])
        self.ser.write(line)
        self.inflight += 1
        self._read_acks(False)

    def band(self, y, data):
        self.send(b"\x10Pip.CURRENT.b(%d,atob('%s'))\n"
                  % (y, base64.b64encode(data)))

    def end_frame(self):
        self.send(b"\x10Pip.CURRENT.e()\n")

    def drain(self, timeout=5):
        deadline = time.time() + timeout
        while self.inflight > 0 and time.time() < deadline:
            self._read_acks(True)
        self.inflight = 0

    def stop(self):
        try:
            self.drain(2)
            self.js("Pip.CURRENT.stop()")
            self.read_until(r"STOPPED", 2)
        except Exception:
            pass


# --------------------------------------------------------------------------
# Streaming thread
# --------------------------------------------------------------------------
class Streamer(threading.Thread):
    def __init__(self, dev, settings, on_stats, on_error):
        super().__init__(daemon=True)
        self.dev = dev
        self.settings = settings  # dict shared with the GUI
        self.on_stats = on_stats
        self.on_error = on_error
        self.running = True
        self.preview = None       # (levels, geom), read by the GUI

    def run(self):
        try:
            self.loop()
        except DeviceError as e:
            self.on_error(str(e))
        except Exception as e:  # keep the GUI alive, show the problem
            self.on_error("%s: %s" % (type(e).__name__, e))
        finally:
            self.dev.stop()

    def loop(self):
        cur_cfg = None
        prev = None
        last_key = 0.0
        hist = []          # (time, payload bytes, wire bytes, rows, captured)
        while self.running:
            s = dict(self.settings)
            src = s["source"]
            if src is None:
                time.sleep(0.2)
                continue
            geom = GEOMS[s["geom"]]
            w, h = geom[0], geom[1]
            cfg = (geom, s["defer"] and draws_into_buffer(geom))
            self.dev.window = s["window"]
            if cfg != cur_cfg:
                self.dev.drain()
                self.dev.start(geom, cfg[1])
                cur_cfg = cfg
                prev = None

            t0 = time.perf_counter()
            img = capture(src, s["direct"])
            if img is None:
                self.on_stats({"msg": "Source not available (closed or "
                               "minimised?)"})
                time.sleep(0.5)
                continue
            t1 = time.perf_counter()
            levels = process(img, w, h, s)
            packed = pack(levels)
            self.preview = (levels, geom)
            t2 = time.perf_counter()

            now = time.time()
            key = (prev is None or not s["delta"]
                   or (s["keyframe"] and now - last_key >= s["keyframe"]))
            if key:
                changed = np.ones(h, dtype=bool)
                last_key = now
            else:
                changed = np.any(packed != prev, axis=1)
            row_bytes = w // 4
            step = row_step(geom[2])
            max_rows = max(step, int(s["line"]) // row_bytes // step * step)
            bands = make_bands(changed, s["gap"], max_rows, step)
            payload = wire = rows = 0
            for a, b in bands:
                data = packed[a:b + 1].tobytes()
                self.dev.band(a, data)
                payload += len(data)
                wire += 26 + len(str(a)) + (len(data) + 2) // 3 * 4
                rows += b - a + 1
            if bands and cfg[1]:
                self.dev.end_frame()
            prev = packed
            t3 = time.perf_counter()

            hist.append((now, payload, wire, rows, h))
            while hist and now - hist[0][0] > 2.0:
                hist.pop(0)
            span = max(now - hist[0][0], 1e-3) if len(hist) > 1 else 1.0
            n = len(hist)
            self.on_stats({
                "fps": (n - 1) / span if n > 1 else 0.0,
                "kbs": sum(x[1] for x in hist) / span / 1024,
                "wire": sum(x[2] for x in hist) / span / 1024,
                "rows": 100.0 * sum(x[3] for x in hist) / max(1, sum(x[4] for x in hist)),
                "frame_kb": payload / 1024,
                "bands": len(bands),
                "cap_ms": (t1 - t0) * 1000,
                "proc_ms": (t2 - t1) * 1000,
                "send_ms": (t3 - t2) * 1000,
                "key": key,
            })

            if s["maxfps"]:
                spare = 1.0 / s["maxfps"] - (time.perf_counter() - t0)
                if spare > 0:
                    time.sleep(spare)


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        self.dev = None
        self.streamer = None
        self.sources = []
        self.stats = {}
        self.settings = {"source": None}
        self.preview_img = None

        root.title("PipStream")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.columnconfigure(0, weight=1)

        left = ttk.Frame(root, padding=8)
        left.grid(row=0, column=0, sticky="nsew")
        right = ttk.Frame(root, padding=8)
        right.grid(row=0, column=1, sticky="ns")

        # Preview of what the Pip-Boy shows.
        ttk.Label(left, text="Pip-Boy preview").pack(anchor="w")
        self.canvas = tk.Canvas(left, width=480, height=320, bg="black",
                                highlightthickness=1,
                                highlightbackground="#444")
        self.canvas.pack()
        self.canvas_img = self.canvas.create_image(0, 0, anchor="nw")
        self.stats_var = tk.StringVar(value="Not connected.")
        ttk.Label(left, textvariable=self.stats_var, justify="left",
                  font=("Consolas", 10)).pack(anchor="w", pady=(8, 0))

        # Device
        dev = ttk.LabelFrame(right, text="Device", padding=6)
        dev.pack(fill="x")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(dev, textvariable=self.port_var,
                                     width=14, state="readonly")
        self.port_box.grid(row=0, column=0)
        ttk.Button(dev, text="Refresh", command=self.refresh_ports).grid(
            row=0, column=1, padx=4)
        self.conn_btn = ttk.Button(dev, text="Connect", command=self.toggle_connect)
        self.conn_btn.grid(row=0, column=2)
        ttk.Button(dev, text="Install holotape", command=self.install).grid(
            row=1, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        self.dev_status = tk.StringVar(value="Disconnected")
        ttk.Label(dev, textvariable=self.dev_status, wraplength=300).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # Source
        srcf = ttk.LabelFrame(right, text="Source", padding=6)
        srcf.pack(fill="x", pady=(8, 0))
        self.src_var = tk.StringVar()
        self.src_box = ttk.Combobox(srcf, textvariable=self.src_var,
                                    width=40, state="readonly")
        self.src_box.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.src_box.bind("<<ComboboxSelected>>", lambda e: self.sync())
        ttk.Button(srcf, text="Refresh list", command=self.refresh_sources).grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        self.direct_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(srcf, text="Capture window directly (works when "
                        "covered; some apps show blank)",
                        variable=self.direct_var, command=self.sync).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # Output
        outf = ttk.LabelFrame(right, text="Output", padding=6)
        outf.pack(fill="x", pady=(8, 0))
        self.geom_var = tk.StringVar(value=list(GEOMS)[0])
        self.fit_var = tk.StringVar(value=FITS[0])
        self.combo(outf, 0, "Resolution", self.geom_var, list(GEOMS), 34)
        self.combo(outf, 1, "Fit", self.fit_var, FITS, 34)

        # Image
        imgf = ttk.LabelFrame(right, text="Image", padding=6)
        imgf.pack(fill="x", pady=(8, 0))
        self.dither_var = tk.StringVar(value=DITHERS[0])
        self.combo(imgf, 0, "Dither", self.dither_var, DITHERS, 24)
        self.bright_var = tk.DoubleVar(value=0.0)
        self.contrast_var = tk.DoubleVar(value=1.0)
        self.gamma_var = tk.DoubleVar(value=1.0)
        self.slider(imgf, 1, "Brightness", self.bright_var, -0.5, 0.5)
        self.slider(imgf, 2, "Contrast", self.contrast_var, 0.3, 3.0)
        self.slider(imgf, 3, "Gamma", self.gamma_var, 0.3, 3.0)
        self.invert_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(imgf, text="Invert", variable=self.invert_var,
                        command=self.sync).grid(row=4, column=0, sticky="w")
        ttk.Button(imgf, text="Reset", command=self.reset_image).grid(
            row=4, column=1, sticky="e")

        # Debug
        dbg = ttk.LabelFrame(right, text="Debug", padding=6)
        dbg.pack(fill="x", pady=(8, 0))
        self.delta_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(dbg, text="Send only changed rows",
                        variable=self.delta_var, command=self.sync).grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.defer_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(dbg, text="Flip once per frame (no tearing; not 2x/3x)",
                        variable=self.defer_var, command=self.sync).grid(
            row=1, column=0, columnspan=2, sticky="w")
        self.gap_var = tk.IntVar(value=2)
        self.key_var = tk.IntVar(value=10)
        self.window_var = tk.IntVar(value=2)
        self.fps_var = tk.IntVar(value=15)
        self.spin(dbg, 2, "Merge row gaps up to", self.gap_var, 0, 40)
        self.spin(dbg, 3, "Full refresh every (s, 0 = off)", self.key_var, 0, 120)
        self.spin(dbg, 4, "Lines in flight", self.window_var, 1, 4)
        self.spin(dbg, 5, "Max fps (0 = unlimited)", self.fps_var, 0, 30)
        self.line_var = tk.StringVar(value=LINE_SIZES[0])
        self.combo(dbg, 6, "Max bytes per line", self.line_var, LINE_SIZES, 8)

        self.go_btn = ttk.Button(right, text="Start streaming",
                                 command=self.toggle_stream, state="disabled")
        self.go_btn.pack(fill="x", pady=(10, 0))

        for v in (self.geom_var, self.fit_var, self.dither_var, self.line_var):
            v.trace_add("write", lambda *a: self.sync())
        for v in (self.bright_var, self.contrast_var, self.gamma_var,
                  self.gap_var, self.key_var, self.window_var, self.fps_var):
            v.trace_add("write", lambda *a: self.sync())

        self.refresh_ports()
        self.refresh_sources()
        self.sync()
        self.tick()

    # --- widget helpers ---------------------------------------------------
    def combo(self, parent, row, label, var, values, width):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        ttk.Combobox(parent, textvariable=var, values=values, width=width,
                     state="readonly").grid(row=row, column=1, sticky="e",
                                            pady=1)

    def slider(self, parent, row, label, var, lo, hi):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        ttk.Scale(parent, variable=var, from_=lo, to=hi, length=180).grid(
            row=row, column=1, sticky="e")

    def spin(self, parent, row, label, var, lo, hi):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        ttk.Spinbox(parent, textvariable=var, from_=lo, to=hi, width=5).grid(
            row=row, column=1, sticky="e", pady=1)

    def reset_image(self):
        self.bright_var.set(0.0)
        self.contrast_var.set(1.0)
        self.gamma_var.set(1.0)
        self.invert_var.set(False)
        self.sync()

    # --- settings shared with the streamer -------------------------------
    def sync(self):
        def num(var, default):
            try:
                return var.get()
            except tk.TclError:
                return default
        idx = self.src_box.current()
        self.settings.update({
            "source": self.sources[idx] if 0 <= idx < len(self.sources) else None,
            "direct": self.direct_var.get(),
            "geom": self.geom_var.get(),
            "fit": self.fit_var.get(),
            "dither": self.dither_var.get(),
            "brightness": num(self.bright_var, 0.0),
            "contrast": num(self.contrast_var, 1.0),
            "gamma": max(0.1, num(self.gamma_var, 1.0)),
            "invert": self.invert_var.get(),
            "delta": self.delta_var.get(),
            "defer": self.defer_var.get(),
            "gap": max(0, num(self.gap_var, 2)),
            "keyframe": max(0, num(self.key_var, 10)),
            "window": min(4, max(1, num(self.window_var, 2))),
            "maxfps": max(0, num(self.fps_var, 15)),
            "line": self.line_var.get(),
        })

    # --- device -------------------------------------------------------------
    def refresh_ports(self):
        ports = list(serial.tools.list_ports.comports())
        names = [p.device for p in ports]
        self.port_box["values"] = names
        best = next((p.device for p in ports if p.vid == 0x0483), None)
        if best or (names and not self.port_var.get()):
            self.port_var.set(best or names[0])

    def toggle_connect(self):
        if self.dev:
            self.disconnect()
            return
        port = self.port_var.get()
        if not port:
            messagebox.showerror("PipStream", "No serial port selected.")
            return
        try:
            self.dev = Device(port)
            problem = self.dev.check()
        except (serial.SerialException, DeviceError) as e:
            self.disconnect()
            messagebox.showerror("PipStream", str(e))
            return
        self.conn_btn.config(text="Disconnect")
        if problem:
            self.dev_status.set(problem)
            self.go_btn.config(state="disabled")
        else:
            self.dev_status.set("Connected to PipStream on %s" % port)
            self.go_btn.config(state="normal")
            self.stats_var.set("Ready.")

    def disconnect(self):
        self.stop_stream()
        if self.dev:
            self.dev.close()
        self.dev = None
        self.conn_btn.config(text="Connect")
        self.go_btn.config(state="disabled")
        self.dev_status.set("Disconnected")

    def install(self):
        if self.streamer:
            return
        path = filedialog.askopenfilename(
            title="Choose the built PipStream holotape (APP.MIN.JS or APP.JS)",
            initialdir=DIST_DIR if os.path.isdir(DIST_DIR) else HERE,
            filetypes=[("Holotape script", "*.JS *.js"), ("All files", "*.*")])
        if not path:
            return
        temp = self.dev is None
        try:
            if temp:
                self.dev = Device(self.port_var.get())
            size = self.dev.install(path)
            messagebox.showinfo(
                "PipStream", "Installed %s (%d bytes).\nOpen (or reopen) "
                "PIPSTREAM on the Pip-Boy, then Connect." % (DEVICE_APP, size))
        except (OSError, serial.SerialException, DeviceError) as e:
            messagebox.showerror("PipStream", str(e))
        finally:
            self.disconnect()

    # --- streaming --------------------------------------------------------
    def toggle_stream(self):
        if self.streamer:
            self.stop_stream()
        else:
            self.start_stream()

    def start_stream(self):
        if not self.dev or self.settings["source"] is None:
            messagebox.showinfo("PipStream", "Connect and pick a source first.")
            return
        self.stats = {}
        self.streamer = Streamer(self.dev, self.settings, self.set_stats,
                                 self.stream_error)
        self.streamer.start()
        self.go_btn.config(text="Stop streaming")

    def stop_stream(self):
        if self.streamer:
            self.streamer.running = False
            self.streamer.join(timeout=8)
            self.streamer = None
        self.go_btn.config(text="Start streaming")

    def set_stats(self, st):
        self.stats = st

    def stream_error(self, msg):
        self.root.after(0, lambda: self.handle_stream_error(msg))

    def handle_stream_error(self, msg):
        self.stop_stream()
        self.stats_var.set("Stopped: error")
        messagebox.showerror("PipStream", msg)

    # --- periodic GUI update ----------------------------------------------
    def tick(self):
        st = self.stats
        if self.streamer and st:
            if "msg" in st:
                self.stats_var.set(st["msg"])
            else:
                self.stats_var.set(
                    "%5.1f fps   %5.1f KB/s data  (%5.1f KB/s on USB)\n"
                    "rows sent %5.1f%%   last frame %5.1f KB in %d band(s)%s\n"
                    "capture %4.0f ms   process %4.0f ms   send %4.0f ms" % (
                        st["fps"], st["kbs"], st["wire"], st["rows"],
                        st["frame_kb"], st["bands"],
                        "  [full refresh]" if st["key"] else "",
                        st["cap_ms"], st["proc_ms"], st["send_ms"]))
        if self.streamer and self.streamer.preview is not None:
            levels, (w, h, s, x, y) = self.streamer.preview
            im = Image.frombytes("P", (w, h), levels.tobytes())
            im.putpalette(PREVIEW_PALETTE + [0] * (252 * 3))
            if s != 1:
                im = im.resize((min(480, round(w * s)), min(320, round(h * s))),
                               Image.Resampling.NEAREST)
            screen = Image.new("P", (480, 320), 0)
            screen.putpalette(PREVIEW_PALETTE + [0] * (252 * 3))
            screen.paste(im, (x, y))
            self.preview_img = ImageTk.PhotoImage(screen.convert("RGB"))
            self.canvas.itemconfig(self.canvas_img, image=self.preview_img)
        self.root.after(100, self.tick)

    def refresh_sources(self):
        cur = self.src_var.get()
        self.sources = list_sources()
        labels = [s.label for s in self.sources]
        self.src_box["values"] = labels
        self.src_var.set(cur if cur in labels else labels[0])
        self.sync()

    def on_close(self):
        self.disconnect()
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
