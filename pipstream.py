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
    Each frame is captured, scaled to 480x320, adjusted, dithered to 4 grey
    levels and packed as 2bpp (the native format of the Pip-Boy screen
    buffer).

    With "Compressed stream" on, each frame is encoded against the previous
    one (skip unchanged bytes, run-length encode the rest). With "Turbo USB"
    the holotape's native code (PIPDEC.BIN) receives it straight from the
    USB hardware in short sessions; without, it goes as raw-binary Espruino
    EVAL packets calling Pip.CURRENT.d(). Either way the native decoder
    draws it straight to the LCD. Its source is the holotape's
    storage/PIPDEC.c.

    Otherwise bands of rows are sent over the USB console as
    Pip.CURRENT.b(row, atob('...')) calls; with "send only changed rows"
    on, rows identical to the previous frame are skipped entirely.
    Every line or packet is acked, and at most N are in flight.

Close the Espruino Web IDE / pip-boy.com tab first: only one program can
hold the serial port.
"""

import base64
import ctypes
import ctypes.wintypes as W
import os
import re
import struct
import sys
import threading
import time
import tkinter as tk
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
DEVICE_DEC = DEVICE_DIR + "/PIPDEC.BIN"

# Output geometry (W, H, scale, X, Y): the full 480x320 screen. Smaller,
# upscaled sizes were dropped in 2.0: with the compressed stream they were
# no faster, and the scaled ones drew slowly.
GEOM = (480, 320, 1, 0, 0)


FITS = ["Letterbox", "Crop to fill", "Stretch"]
DITHERS = ["Bayer 2x2", "Bayer 4x4", "Bayer 8x8", "Floyd-Steinberg", "None"]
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


def make_bands(changed, gap, max_rows):
    """Row ranges [(start, end_inclusive)] covering every changed row."""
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
    split = []
    for a, b in out:
        while a <= b:
            split.append((a, min(b, a + max_rows - 1)))
            a += max_rows
    return split


# --------------------------------------------------------------------------
# Compressed stream (decoded by PIPDEC.BIN on the Pip-Boy, straight to LCD)
# --------------------------------------------------------------------------
# Byte ops over the packed frame, in raster order:
#   0x00-0x3F literal n=op+1 bytes follow     0x40-0x7F repeat n=(op&63)+3
#   0x80-0xBF skip n=(op&63)+1                0xC0-0xFF skip n=((op&63)<<8|next)+1
# A packet is a 2-byte little-endian frame offset followed by whole ops, so
# every packet decodes on its own. Packets travel as Espruino EVAL packets
# carrying Pip.CURRENT.d("<raw bytes>"), with only \ " \n \r \0 escaped.

# Escaped size of each byte value inside a JS string literal.
ESC_LEN = np.ones(256, np.int64)
ESC_LEN[[0x5C, 0x22, 0x0A, 0x0D]] = 2
ESC_LEN[0] = 4
PKT_PREFIX = b'Pip.CURRENT.d("'
PKT_SUFFIX = b'")'
PKT_MAX = 0x1FFF  # Espruino packet length limit


def js_escape(data):
    return (data.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
            .replace(b"\n", b"\\n").replace(b"\r", b"\\r")
            .replace(b"\x00", b"\\x00"))


def skip_ops(n):
    out = bytearray()
    while n > 0:
        m = min(n, 16384)
        if m <= 64:
            out.append(0x80 | (m - 1))
        else:
            out += bytes((0xC0 | ((m - 1) >> 8), (m - 1) & 255))
        n -= m
    return bytes(out)


def encode_packets(cur, prev, limit):
    """Encodes frame `cur` (flat uint8 array) against `prev` (None for a key
    frame) into packet payloads whose escaped size is at most `limit`.
    Returns (payloads, bytes_drawn)."""
    n = cur.size
    changed = np.ones(n, bool) if prev is None else cur != prev
    if not changed.any():
        return [], 0
    # Unchanged runs shorter than 3 bytes cost more to skip than to resend,
    # unless they run to the end of the frame.
    same = (~changed).astype(np.int8)
    e = np.flatnonzero(np.diff(np.concatenate(([0], same, [0]))))
    us, ue = e[0::2], e[1::2]
    short = (ue - us < 3) & (ue < n)
    if short.any():
        d = np.zeros(n + 1, np.int64)
        np.add.at(d, us[short], 1)
        np.add.at(d, ue[short], -1)
        changed |= np.cumsum(d[:n]) > 0
    e = np.flatnonzero(np.diff(np.concatenate(([0], changed.astype(np.int8), [0]))))
    seg_s, seg_e = e[0::2], e[1::2]
    # Boundaries of runs of equal bytes, for repeat ops.
    runb = np.flatnonzero(cur[1:] != cur[:-1]) + 1
    cs = np.concatenate(([0], np.cumsum(ESC_LEN[cur])))
    buf = cur.tobytes()

    packets = []
    pkt = None
    pos = esc = 0

    def add(at, op, cover, op_esc):
        nonlocal pkt, pos, esc
        if pkt is not None:
            gap = skip_ops(at - pos) if at > pos else b""
            gap_esc = int(ESC_LEN[np.frombuffer(gap, np.uint8)].sum()) if gap else 0
            if esc + gap_esc + op_esc <= limit:
                pkt += gap
                pkt += op
                esc += gap_esc + op_esc
                pos = at + cover
                return
            packets.append(bytes(pkt))
        hdr = bytes((at & 255, at >> 8))
        pkt = bytearray(hdr)
        pkt += op
        esc = int(ESC_LEN[hdr[0]] + ESC_LEN[hdr[1]]) + op_esc
        pos = at + cover

    def literal(a, b):
        while a < b:
            m = min(64, b - a)
            add(a, bytes((m - 1,)) + buf[a:a + m], m,
                int(ESC_LEN[m - 1] + cs[a + m] - cs[a]))
            a += m

    drawn = 0
    for a, b in zip(seg_s.tolist(), seg_e.tolist()):
        drawn += b - a
        lo, hi = np.searchsorted(runb, [a, b], side="right")
        starts = [a] + runb[lo:hi].tolist()
        ends = starts[1:] + [b]
        lit = a
        for s, t in zip(starts, ends):
            L = t - s
            if L < 3:
                continue
            literal(lit, s)
            v = buf[s]
            while L >= 3:
                m = min(66, L)
                if L - m in (1, 2) and m > 3:
                    m = L - 3 if L - 3 >= 3 else m  # keep the remainder >= 3
                op = bytes((0x40 | (m - 3), v))
                add(s, op, m, int(ESC_LEN[op[0]] + ESC_LEN[v]))
                s += m
                L -= m
            lit = s  # 0..2 leftover bytes join the next literal
        literal(lit, b)
    if pkt is not None:
        packets.append(bytes(pkt))
    return packets, drawn


# Turbo transport: the holotape's native code takes the USB data endpoint
# from Espruino for short sessions (~900 KB/s instead of ~200 KB/s). The
# Pip-Boy sends TURBO_CREDIT when it can take one message, TURBO_END when a
# session is over. The PC answers every credit with exactly one message (a
# frame, TURBO_NONE or TURBO_QUIT) and sends nothing without a credit, so a
# session never ends with a frame on its way.
TURBO_CREDIT = 0xA5
TURBO_END = 0xA6
TURBO_QUIT = b"Q\0\0\0\0\0"
TURBO_NONE = b"N\0\0\0\0\0"
TURBO_IDLE_ANSWER = 0.05   # s a credit is held before answering "nothing new"


def turbo_message(cur, prev):
    """One turbo message for frame `cur` (flat uint8 array) against `prev`
    (None for a key frame): 'F', 0, offset (u16 LE), length (u16 LE), then
    the stream. Returns (message, bytes_drawn); message is b"" if nothing
    changed."""
    pk, drawn = encode_packets(cur, prev, 1 << 30)
    if not pk:
        return b"", 0
    p = pk[0]
    return b"F\0" + p[:2] + struct.pack("<H", len(p) - 2) + p[2:], drawn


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
        self.rx = bytearray()
        self.pkt_bad = 0       # packets the device NAKed or could not draw
        self.has_d = False     # holotape supports the compressed stream
        self.has_tb = False    # ... and turbo sessions
        self.turbo = False     # streaming in turbo mode now
        self.credit = False    # holding a turbo credit (must answer it)
        self.credit_t = 0.0    # when it arrived
        time.sleep(0.2)
        # Clears any half-typed console line. If the Pip-Boy is still running
        # turbo sessions from an earlier connection, the session takes this
        # byte as a bad header, ends turbo (TURBO ERR -6) and swallows the
        # rest for 0.1 s, so wait a little longer than that.
        self.ser.write(b"\x03")
        time.sleep(0.5)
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
        self.has_d = self.ask("typeof Pip.CURRENT.d", "D") == "function"
        self.has_tb = self.ask("!!Pip.CURRENT.tb", "TB") == "true"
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
        # The native decoder sits next to the script (PIPDEC.bin in the repo).
        folder = os.path.dirname(path)
        dec = next((os.path.join(folder, f) for f in os.listdir(folder)
                    if f.upper() == "PIPDEC.BIN"), None)
        if dec:
            with open(dec, "rb") as fh:
                bin_ = fh.read()
            self.js("fs.writeFileSync('%s',atob('%s'))"
                    % (DEVICE_DEC, base64.b64encode(bin_).decode()))
            size = self.ask("fs.statSync('%s').size" % DEVICE_DEC, "SIZE", 10)
            if size != str(len(bin_)):
                raise DeviceError("Decoder upload failed: device has %s bytes, "
                                  "expected %d" % (size, len(bin_)))
        return len(code), bool(dec)

    def start(self, geom, defer, compressed=False, turbo=False):
        w, h, s, x, y = geom
        self.turbo_stop()
        self.inflight = 0
        self.rx.clear()
        self.pkt_bad = 0
        self.ser.reset_input_buffer()
        self.js("Pip.CURRENT.cfg({W:%d,H:%d,S:%r,X:%d,Y:%d,D:%d,C:%d,T:%d})"
                % (w, h, float(s), x, y, 1 if defer else 0,
                   1 if compressed else 0, 1 if turbo else 0))
        m, buf = self.read_until(r"(READY|NODEC ?(\w*))\r?\n", 5)
        if not m:
            raise DeviceError("Pip-Boy did not start streaming:\n%s"
                              % buf.decode("latin1")[-300:])
        if m.group(1).startswith(b"NODEC"):
            if m.group(2) == b"FLAT":
                raise DeviceError(
                    "The Pip-Boy could not set up the decoder's memory "
                    "(NODEC FLAT).\nUpdate the holotape, or untick "
                    "Compressed stream.")
            raise DeviceError(
                "The compressed stream needs %s on the Pip-Boy, and it could "
                "not be loaded.\nReinstall the holotape (2.0 or later), or "
                "untick Compressed stream." % DEVICE_DEC)
        self.turbo = turbo
        self.credit = False
        if turbo:
            self.rx = bytearray(buf[m.end():])  # may already hold a credit
        else:
            self.inflight -= buf[m.end():].count(b"K")

    # --- turbo transport --------------------------------------------------
    def _turbo_pump(self, timeout):
        """Reads what the Pip-Boy sent, waiting up to `timeout` s for a
        credit. Returns True while a credit is held. Raises on a TURBO ERR
        line."""
        deadline = time.time() + timeout
        waiting = self.ser.in_waiting
        if waiting:
            self.rx += self.ser.read(waiting)   # whatever already arrived
        while True:
            i = self.rx.find(bytes((TURBO_CREDIT,)))
            if i >= 0:
                text = bytes(self.rx[:i])
                del self.rx[:i + 1]
                self._turbo_check(text)
                self.credit = True
                self.credit_t = time.time()
            if self.credit or time.time() >= deadline:
                text = bytes(self.rx).replace(bytes((TURBO_END,)), b"")
                self._turbo_check(text)
                self.rx = bytearray(text[-300:])
                return self.credit
            chunk = self.ser.read(self.ser.in_waiting or 1)
            if chunk:
                self.rx += chunk

    def _turbo_answer(self, msg):
        self.credit = False
        self.ser.write(msg)

    def _turbo_check(self, text):
        m = re.search(rb"TURBO ERR (-?\d+)|Uncaught[^\r\n]*", text)
        if m:
            self.turbo = False
            raise DeviceError("The Pip-Boy's turbo USB session failed (%s).\n"
                              "Untick Turbo USB to use packets instead."
                              % m.group(0).decode("latin1"))

    def turbo_send(self, msg):
        """Sends one frame message as the answer to the next credit.
        Returns the bytes sent."""
        if not self.credit and not self._turbo_pump(3):
            raise DeviceError("The Pip-Boy stopped answering (turbo).\n"
                              + bytes(self.rx).decode("latin1")[-200:])
        self._turbo_answer(msg)
        return len(msg)

    def turbo_idle(self):
        """With no new frame to send: answer a credit held for a while with
        TURBO_NONE, so the Pip-Boy's session can end cleanly on time."""
        if (self._turbo_pump(0)
                and time.time() - self.credit_t >= TURBO_IDLE_ANSWER):
            self._turbo_answer(TURBO_NONE)

    def turbo_stop(self):
        """Ends turbo mode cleanly: answer the next credit with quit and
        wait for the Pip-Boy to print TURBO OFF."""
        if not self.turbo:
            return
        self.turbo = False
        try:
            if self.credit or self._turbo_pump(2):
                self._turbo_answer(TURBO_QUIT)
                self.read_until(r"TURBO OFF", 2)
        except DeviceError:
            pass
        self.credit = False
        self.rx.clear()

    def _read_acks(self, block):
        """Counts acks: 'K' for console lines; ACK/NAK plus a RESPONSE
        packet for EVAL packets (DLE SOH len_hi len_lo data)."""
        chunk = self.ser.read(self.ser.in_waiting or (1 if block else 0))
        if not chunk:
            return False
        b = self.rx
        b += chunk
        other = bytearray()
        i = 0
        while i < len(b):
            c = b[i]
            if c == 16:
                if i + 4 > len(b):
                    break
                if b[i + 1] == 1:
                    ln = ((b[i + 2] << 8) | b[i + 3]) & 0x1FFF
                    if i + 4 + ln > len(b):
                        break
                    if bytes(b[i + 4:i + 4 + ln]).strip() != b"0":
                        self.pkt_bad += 1
                    i += 4 + ln
                    continue
            if c == 0x4B or c == 6:      # 'K' or ACK
                self.inflight -= 1
            elif c == 21:                # NAK
                self.inflight -= 1
                self.pkt_bad += 1
            else:
                other.append(c)
            i += 1
        del b[:i]
        other = bytes(other)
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

    def packet(self, payload):
        """Sends one compressed-stream packet as an Espruino EVAL packet.
        Returns the bytes put on the wire."""
        body = PKT_PREFIX + js_escape(payload) + PKT_SUFFIX
        frame = b"\x10\x01" + struct.pack(">H", 0x2000 | len(body)) + body
        self.send(frame)
        return len(frame)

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
        self.rx.clear()

    def stop(self):
        try:
            self.turbo_stop()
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
        # Newest captured frame waiting to be sent: (packed, settings,
        # capture ms, process ms). The capture thread overwrites it, so a
        # slow link skips frames instead of falling behind.
        self.latest = None
        self.cond = threading.Condition()
        self.captured = []        # capture times, for the captured-fps stat

    def run(self):
        cap = threading.Thread(target=self.guard, args=(self.capture_loop,),
                               daemon=True)
        cap.start()
        try:
            self.guard(self.loop)
        finally:
            self.running = False
            with self.cond:
                self.cond.notify_all()
            self.dev.stop()

    def guard(self, fn):
        try:
            fn()
        except DeviceError as e:
            self.running = False
            self.on_error(str(e))
        except Exception as e:  # keep the GUI alive, show the problem
            self.running = False
            self.on_error("%s: %s" % (type(e).__name__, e))

    def capture_loop(self):
        """Captures and dithers frames while the main loop is sending, so
        the USB link is not idle during capture."""
        while self.running:
            s = dict(self.settings)
            src = s["source"]
            if src is None:
                time.sleep(0.2)
                continue
            geom = GEOM
            t0 = time.perf_counter()
            img = capture(src, s["direct"])
            if img is None:
                self.on_stats({"msg": "Source not available (closed or "
                               "minimised?)"})
                time.sleep(0.5)
                continue
            t1 = time.perf_counter()
            levels = process(img, geom[0], geom[1], s)
            packed = pack(levels)
            self.preview = (levels, geom)
            t2 = time.perf_counter()
            with self.cond:
                self.latest = (packed, s, (t1 - t0) * 1000, (t2 - t1) * 1000)
                self.captured.append(time.time())
                self.cond.notify()
            if s["maxfps"]:
                spare = 1.0 / s["maxfps"] - (time.perf_counter() - t0)
                if spare > 0:
                    time.sleep(spare)

    def loop(self):
        cur_cfg = None
        prev = None
        last_key = 0.0
        resends = 0        # frames resent in full after a failed packet
        hist = []          # (time, payload bytes, wire bytes, rows, height)
        while self.running:
            with self.cond:
                if self.latest is None:
                    self.cond.wait(0.02)
                item = self.latest
                self.latest = None
            if not self.running:
                break
            if item is None:
                # No new frame yet: in turbo, a held credit still needs an
                # answer so the Pip-Boy's session can end on time.
                if cur_cfg and cur_cfg[3]:
                    self.dev.turbo_idle()
                continue
            packed, s, cap_ms, proc_ms = item
            geom = GEOM
            w, h = geom[0], geom[1]
            comp = s["compress"] and self.dev.has_d
            turbo = comp and s["turbo"] and self.dev.has_tb
            cfg = (geom, s["defer"] and not comp, comp, turbo)
            self.dev.window = s["window"]
            if cfg != cur_cfg:
                self.dev.drain()
                self.dev.start(geom, cfg[1], comp, turbo)
                cur_cfg = cfg
                prev = None

            t2 = time.perf_counter()
            now = time.time()
            key = (prev is None or not s["delta"]
                   or (s["keyframe"] and now - last_key >= s["keyframe"]))
            if key:
                last_key = now
            row_bytes = w // 4
            payload = wire = rows = 0
            if turbo:
                msg, drawn = turbo_message(
                    packed.reshape(-1), None if key else prev.reshape(-1))
                bands = [msg] if msg else []
                if msg:
                    wire += self.dev.turbo_send(msg)
                    payload += len(msg)
                else:
                    self.dev.turbo_idle()
                rows = drawn / row_bytes
            elif comp:
                # A packet the Pip-Boy could not draw leaves the screen out
                # of step with `prev`: resend everything.
                if self.dev.pkt_bad:
                    self.dev.pkt_bad = 0
                    key = True
                    resends += 1
                bands, drawn = encode_packets(
                    packed.reshape(-1), None if key else prev.reshape(-1),
                    PKT_MAX - len(PKT_PREFIX) - len(PKT_SUFFIX))
                for p in bands:
                    wire += self.dev.packet(p)
                    payload += len(p)
                rows = drawn / row_bytes
            else:
                if key:
                    changed = np.ones(h, dtype=bool)
                else:
                    changed = np.any(packed != prev, axis=1)
                max_rows = max(1, int(s["line"]) // row_bytes)
                bands = make_bands(changed, s["gap"], max_rows)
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
            with self.cond:
                while self.captured and now - self.captured[0] > 2.0:
                    self.captured.pop(0)
                ncap = len(self.captured)
            span = max(now - hist[0][0], 1e-3) if len(hist) > 1 else 1.0
            # Only frames that changed the picture count: an unchanged
            # frame costs nothing to "send".
            sent = [x for x in hist[1:] if x[1]]
            self.on_stats({
                "fps": len(sent) / span if len(hist) > 1 else 0.0,
                "cap_fps": ncap / 2.0,
                "kbs": sum(x[1] for x in hist) / span / 1024,
                "wire": sum(x[2] for x in hist) / span / 1024,
                "rows": 100.0 * sum(x[3] for x in hist) / max(1, sum(x[4] for x in hist)),
                "frame_kb": payload / 1024,
                "bands": len(bands),
                "comp": comp,
                "turbo": turbo,
                "resends": resends,
                "cap_ms": cap_ms,
                "proc_ms": proc_ms,
                "send_ms": (t3 - t2) * 1000,
                "key": key,
            })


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
        # Under the preview so it is always on screen.
        self.go_btn = ttk.Button(left, text="Start streaming",
                                 command=self.toggle_stream, state="disabled")
        self.go_btn.pack(fill="x", pady=(8, 0))

        # Settings in tabs, so the window stays short enough for the screen.
        tabs = ttk.Notebook(right)
        tabs.pack(fill="both", expand=True)
        tab_stream = ttk.Frame(tabs, padding=6)
        tab_image = ttk.Frame(tabs, padding=6)
        tab_debug = ttk.Frame(tabs, padding=6)
        tabs.add(tab_stream, text="Stream")
        tabs.add(tab_image, text="Image")
        tabs.add(tab_debug, text="Debug")

        # Device
        dev = ttk.LabelFrame(tab_stream, text="Device", padding=6)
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
        srcf = ttk.LabelFrame(tab_stream, text="Source", padding=6)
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
        outf = ttk.LabelFrame(tab_stream, text="Output", padding=6)
        outf.pack(fill="x", pady=(8, 0))
        self.fit_var = tk.StringVar(value=FITS[0])
        ttk.Label(outf, text="Resolution").grid(row=0, column=0, sticky="w")
        ttk.Label(outf, text="480x320 (full screen)").grid(
            row=0, column=1, sticky="w")
        self.combo(outf, 1, "Fit", self.fit_var, FITS, 34)
        self.compress_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(outf, text="Compressed stream (fastest)",
                        variable=self.compress_var, command=self.sync).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.turbo_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(outf, text="Turbo USB (native receive, with compressed)",
                        variable=self.turbo_var, command=self.sync).grid(
            row=3, column=0, columnspan=2, sticky="w")

        # Image
        imgf = ttk.LabelFrame(tab_image, text="Image", padding=6)
        imgf.pack(fill="x")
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
        dbg = ttk.LabelFrame(tab_debug, text="Debug", padding=6)
        dbg.pack(fill="x")
        # Each setting is followed by a short note on what it does. "Row
        # mode" is streaming with Compressed stream off.
        self.delta_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(dbg, text="Send only changes",
                        variable=self.delta_var, command=self.sync).grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.note(dbg, 1, "Skip what is the same as the last frame. Off resends "
                  "the whole picture every frame (slow; for testing).")
        self.defer_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(dbg, text="Flip once per frame",
                        variable=self.defer_var, command=self.sync).grid(
            row=2, column=0, columnspan=2, sticky="w")
        self.note(dbg, 3, "Row mode only: show each frame all at once (no "
                  "tearing) instead of band by band (less delay).")
        self.gap_var = tk.IntVar(value=2)
        self.key_var = tk.IntVar(value=10)
        self.window_var = tk.IntVar(value=2)
        self.fps_var = tk.IntVar(value=30)
        self.spin(dbg, 4, "Merge row gaps up to", self.gap_var, 0, 40)
        self.note(dbg, 5, "Row mode only: changed rows this close together "
                  "are sent as one band (fewer, larger sends).")
        self.spin(dbg, 6, "Full refresh every (s, 0 = off)", self.key_var, 0, 120)
        self.note(dbg, 7, "Resend the whole picture this often, to clear any "
                  "leftover glitches on the Pip-Boy.")
        self.spin(dbg, 8, "Lines in flight", self.window_var, 1, 4)
        self.note(dbg, 9, "Not used by Turbo USB: how many sends can wait for "
                  "the Pip-Boy's reply at once. More is faster but uses its "
                  "memory.")
        self.spin(dbg, 10, "Max capture fps (0 = unlimited)", self.fps_var, 0, 60)
        self.note(dbg, 11, "Caps how often the screen is captured, to save PC "
                  "CPU. Frames the Pip-Boy cannot take in time are skipped.")
        self.line_var = tk.StringVar(value=LINE_SIZES[0])
        self.combo(dbg, 12, "Max bytes per line", self.line_var, LINE_SIZES, 8)
        self.note(dbg, 13, "Row mode only: largest single send. Lower it if "
                  "the Pip-Boy reports low memory.")

        for v in (self.fit_var, self.dither_var, self.line_var):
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

    def note(self, parent, row, text):
        """A short grey explanation under a setting."""
        ttk.Label(parent, text=text, foreground="#666", font=("Segoe UI", 8),
                  wraplength=360, justify="left").grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(0, 6))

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
            "fit": self.fit_var.get(),
            "dither": self.dither_var.get(),
            "brightness": num(self.bright_var, 0.0),
            "contrast": num(self.contrast_var, 1.0),
            "gamma": max(0.1, num(self.gamma_var, 1.0)),
            "invert": self.invert_var.get(),
            "delta": self.delta_var.get(),
            "compress": self.compress_var.get(),
            "turbo": self.turbo_var.get(),
            "defer": self.defer_var.get(),
            "gap": max(0, num(self.gap_var, 2)),
            "keyframe": max(0, num(self.key_var, 10)),
            "window": min(4, max(1, num(self.window_var, 2))),
            "maxfps": max(0, num(self.fps_var, 30)),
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
            self.dev_status.set(
                "Connected to PipStream on %s" % port + (
                    "" if self.dev.has_tb else
                    "\n(older holotape: no turbo USB; update it)" if self.dev.has_d
                    else "\n(older holotape: no compressed stream; update it)"))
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
            size, dec = self.dev.install(path)
            messagebox.showinfo(
                "PipStream", "Installed %s (%d bytes)%s.\nOpen (or reopen) "
                "PIPSTREAM on the Pip-Boy, then Connect." % (
                    DEVICE_APP, size,
                    " and %s" % DEVICE_DEC if dec else
                    ".\nNo PIPDEC.BIN next to it, so the compressed stream "
                    "will not be available"))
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
                    "%5.1f fps updated (%4.1f captured)   %5.1f KB/s data  "
                    "(%5.1f KB/s on USB)\n"
                    "%s %5.1f%%   last frame %5.1f KB in %d %s%s\n"
                    "capture %4.0f ms   process %4.0f ms   send %4.0f ms%s" % (
                        st["fps"], st["cap_fps"], st["kbs"], st["wire"],
                        "changed" if st["comp"] else "rows sent", st["rows"],
                        st["frame_kb"], st["bands"],
                        "turbo message(s)" if st["turbo"] else
                        "packet(s)" if st["comp"] else "band(s)",
                        "  [full refresh]" if st["key"] else "",
                        st["cap_ms"], st["proc_ms"], st["send_ms"],
                        "\nfailed packets (frame resent): %d" % st["resends"]
                        if st["comp"] else ""))
        if self.streamer and self.streamer.preview is not None:
            levels, (w, h, s, x, y) = self.streamer.preview
            im = Image.frombytes("P", (w, h), levels.tobytes())
            im.putpalette(PREVIEW_PALETTE + [0] * (252 * 3))
            self.preview_img = ImageTk.PhotoImage(im.convert("RGB"))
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
