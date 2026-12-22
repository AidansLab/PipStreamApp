#!/usr/bin/env python3
"""
PipStream: stream a screen or window from this PC to the Pip-Boy 3000.

Install the PipStream holotape on the Pip-Boy (from pip-boy.com), open it,
then run:
    python pipstream.py

https://github.com/AidansLab/PipStreamApp

Runs on Windows, macOS and Linux (X11 and Wayland). Requirements: Python 3
with the packages in requirements.txt (pyserial, numpy and Pillow
everywhere, plus the capture packages for your platform):
    pip install -r requirements.txt

Screen capture is platform code with the same functions: wincap.py on
Windows, waylandcap.py in Wayland sessions, unixcap.py on macOS and X11.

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
import collections
import csv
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
    from PIL import Image, ImageTk
except ImportError as e:
    sys.exit("Missing package (%s). Install with:\n"
             "  pip install -r requirements.txt" % e.name)

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
if not (IS_WIN or IS_MAC or sys.platform.startswith("linux")):
    sys.exit("PipStream runs on Windows, macOS and Linux only.")

# Screen capture and keep-awake for this platform (same functions in all
# three): Windows; Wayland sessions (portal + PipeWire; PIPSTREAM_CAPTURE=x11
# forces X11 capture, which under Wayland only sees XWayland programs);
# macOS and X11.
IS_WAYLAND = (not IS_WIN and not IS_MAC
              and (os.environ.get("XDG_SESSION_TYPE") == "wayland"
                   or bool(os.environ.get("WAYLAND_DISPLAY")))
              and os.environ.get("PIPSTREAM_CAPTURE", "").lower() != "x11")
try:
    if IS_WIN:
        import wincap as cap        # also makes the process DPI aware
    elif IS_WAYLAND:
        import waylandcap as cap
    else:
        import unixcap as cap
except ImportError as e:
    sys.exit("Missing package (%s). Install with:\n"
             "  pip install -r requirements.txt" % e.name)

# Fonts: Windows' own; elsewhere Tk's built-in named fonts, which map to
# the system's UI and monospace fonts.
FONT_MONO = ("Consolas", 10) if IS_WIN else "TkFixedFont"
FONT_SMALL = ("Segoe UI", 8) if IS_WIN else "TkSmallCaptionFont"

# Folder of the script, or of PipStream.exe when built with build_exe.bat
# (PyInstaller unpacks bundled files to sys._MEIPASS instead).
FROZEN = getattr(sys, "frozen", False)
HERE = os.path.dirname(sys.executable if FROZEN else os.path.abspath(__file__))
ICON = os.path.join(getattr(sys, "_MEIPASS", HERE), "pipstream.ico")
# Record log output: next to the app, except the macOS app, whose folder is
# inside PipStream.app (writing there breaks its signature, and fails when
# it is in /Applications).
LOG_DIR = (os.path.expanduser("~/Library/Logs/PipStream") if IS_MAC and FROZEN
           else os.path.join(HERE, "logs"))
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
# Turbo session length asked of the Pip-Boy (PipStream 2.1+; older ones use
# 300). Espruino gets no USB or event time during a session, and long ones
# end in TURBO ERR -6: measured on firmware 2v29.421 with full-colour
# frames, 900 ms failed within seconds, 500 ms within a minute, 200 and
# 100 ms not at all. Sessions run back to back, so short ones cost little.
TURBO_SESSION_MS = 200
# Longest turbo message. A session can only end between messages, so a long
# one on a slow link would stretch it: a whole RGB565 frame is up to 310 KB,
# 1.2 s at 255 KB/s. Bigger frames go as several messages, each a band of
# rows.
TURBO_MSG_MAX = 32768
# Judging the USB port by the speed turbo messages really get (see
# Device.link_speed). Windows PCs measured 900-1050 KB/s in every mode; a
# slow Linux link 255. Short messages are mostly overhead, so not counted.
LINK_MIN_BYTES = 8192
LINK_SAMPLES = 20       # messages needed for a verdict
LINK_GOOD = 800         # KB/s
LINK_SLOW = 500         # KB/s; below this, warn
LINK_STARVED = 0.55     # ... if the Pip-Boy waited for data this much


def _chunks(pos, length, size_of, count):
    """Splits items (start pos, length) into count[i] chunks each; size_of
    gives each chunk's size from (length, count, index in item). Returns
    chunk (positions, sizes)."""
    k = np.repeat(np.arange(len(pos)), count)
    first = np.concatenate(([0], np.cumsum(count)))[:-1]
    j = np.arange(k.size) - first[k]
    sz = size_of(length[k], count[k], j)
    before = np.cumsum(sz) - sz          # running total over all chunks
    start = before[first][k]             # ... at the first chunk of the item
    return pos[k] + before - start, sz


def encode_stream(cur, prev):
    """Turbo stream for frame `cur` (flat array) against `prev` (None for a
    key frame), in the same ops as encode_packets but vectorised and
    unescaped. The ops count array elements (units): bytes for uint8, RGB565
    pixels for uint16 (2 bytes each, little-endian, in literals/repeats).
    Returns (start offset, stream bytes, units drawn)."""
    n = cur.size
    c = np.ones(n, bool) if prev is None else cur != prev
    if not c.any():
        return 0, b"", 0
    # Unchanged runs shorter than 3 bytes cost more to skip than to resend,
    # unless they run to the end of the frame.
    e = np.flatnonzero(np.diff(np.concatenate(([0], (~c).astype(np.int8), [0]))))
    us, ue = e[0::2], e[1::2]
    short = (ue - us < 3) & (ue < n)
    if short.any():
        d = np.zeros(n + 1, np.int64)
        np.add.at(d, us[short], 1)
        np.add.at(d, ue[short], -1)
        c |= np.cumsum(d[:n]) > 0
    # Pieces: changed runs of one byte value. 3+ long ones become repeats;
    # touching shorter ones merge into literals.
    diff = cur[1:] != cur[:-1]
    st = c.copy()
    st[1:] &= ~c[:-1] | diff
    en = c.copy()
    en[:-1] &= ~c[1:] | diff
    ps = np.flatnonzero(st)
    pe = np.flatnonzero(en) + 1
    rep = pe - ps >= 3
    gs = np.ones(ps.size, bool)
    gs[1:] = rep[1:] | rep[:-1] | (ps[1:] != pe[:-1])
    gi = np.flatnonzero(gs)
    g_s = ps[gi]
    g_e = pe[np.concatenate((gi[1:], [ps.size])) - 1]
    g_rep = rep[gi]
    g_len = g_e - g_s
    # Chunks: skips over the gaps between groups, repeats (3..66, spread
    # evenly), literals (64s, then the rest).
    gap = g_s[1:] - g_e[:-1]
    gpos = g_e[:-1][gap > 0]
    gap = gap[gap > 0]
    k_pos, k_sz = _chunks(gpos, gap,
                          lambda L, k, j: np.where(j < k - 1, 16384, L - 16384 * (k - 1)),
                          -(-gap // 16384))
    r_pos, r_sz = _chunks(g_s[g_rep], g_len[g_rep],
                          lambda L, k, j: L // k + (j < L % k),
                          -(-g_len[g_rep] // 66))
    l_pos, l_sz = _chunks(g_s[~g_rep], g_len[~g_rep],
                          lambda L, k, j: np.where(j < k - 1, 64, L - 64 * (k - 1)),
                          -(-g_len[~g_rep] // 64))
    kind = np.concatenate((np.zeros(k_pos.size, np.int8), np.ones(r_pos.size, np.int8),
                           np.full(l_pos.size, 2, np.int8)))
    pos = np.concatenate((k_pos, r_pos, l_pos))
    m = np.concatenate((k_sz, r_sz, l_sz))
    o = np.argsort(pos, kind="stable")
    kind, pos, m = kind[o], pos[o], m[o]
    us = cur.itemsize
    cb = np.ascontiguousarray(cur).astype(cur.dtype.newbyteorder("<")).view(np.uint8)
    out_sz = np.where(kind == 0, np.where(m <= 64, 1, 2),
                      np.where(kind == 1, 1 + us, 1 + m * us))
    off = np.cumsum(out_sz) - out_sz
    out = np.zeros(int(out_sz.sum()), np.uint8)
    sk = kind == 0
    s1 = sk & (m <= 64)
    s2 = sk & (m > 64)
    out[off[s1]] = 0x80 | (m[s1] - 1)
    out[off[s2]] = 0xC0 | ((m[s2] - 1) >> 8)
    out[off[s2] + 1] = (m[s2] - 1) & 255
    rk = kind == 1
    out[off[rk]] = 0x40 | (m[rk] - 3)
    for b in range(us):
        out[off[rk] + 1 + b] = cb[pos[rk] * us + b]
    lk = kind == 2
    lm, lo, lp = m[lk], off[lk], pos[lk]
    out[lo] = lm - 1
    if lm.size:
        lb = lm * us
        ch = np.repeat(np.arange(lm.size), lb)
        w = np.arange(ch.size) - (np.cumsum(lb) - lb)[ch]
        out[lo[ch] + 1 + w] = cb[lp[ch] * us + w]
    return int(g_s[0]), out.tobytes(), int(g_len.sum())


def _changed_segments(cur, prev):
    """Changed runs [start, end) of `cur` vs `prev` (None: everything), with
    unchanged gaps shorter than 3 units merged in, as encode_stream does."""
    n = cur.size
    c = np.ones(n, bool) if prev is None else cur != prev
    if not c.any():
        return np.zeros(0, np.int64), np.zeros(0, np.int64)
    e = np.flatnonzero(np.diff(np.concatenate(([0], (~c).astype(np.int8), [0]))))
    us, ue = e[0::2], e[1::2]
    short = (ue - us < 3) & (ue < n)
    if short.any():
        d = np.zeros(n + 1, np.int64)
        np.add.at(d, us[short], 1)
        np.add.at(d, ue[short], -1)
        c |= np.cumsum(d[:n]) > 0
    e = np.flatnonzero(np.diff(np.concatenate(([0], c.astype(np.int8), [0]))))
    return e[0::2], e[1::2]


def _varints(v):
    """LEB128-style varints (7 bits a byte, low first) for an int array:
    returns ((len(v), 3) uint8 bytes, lengths)."""
    v = v.astype(np.int64)
    ln = np.where(v < 128, 1, np.where(v < 16384, 2, 3))
    b = np.zeros((v.size, 3), np.uint8)
    b[:, 0] = (v & 127) | np.where(ln > 1, 128, 0)
    b[:, 1] = ((v >> 7) & 127) | np.where(ln > 2, 128, 0)
    b[:, 2] = (v >> 14) & 127
    return b, ln


def _wrap(v, bits):
    m = 1 << bits
    return ((v + m // 2) & (m - 1)) - m // 2


def encode_q565(cur, prev):
    """RGB565 pixel stream ('R' frames; format in PIPDEC.c) for frame `cur`
    (flat uint16) against `prev` (None for a key frame). Changed areas are
    coded pixel by pixel as small colour differences from the pixel before
    (1-2 bytes), repeats (1 byte for up to 62) or raw pixels (3 bytes).
    Returns (start pixel, stream bytes, pixels drawn)."""
    ss, se = _changed_segments(cur, prev)
    if not ss.size:
        return 0, b"", 0
    cnt = se - ss
    nseg = ss.size
    # every changed pixel, in order, and the pixel the decoder had before it
    seg_of = np.repeat(np.arange(nseg), cnt)
    first = np.concatenate(([0], np.cumsum(cnt)))[:-1]
    idx = ss[seg_of] + (np.arange(seg_of.size) - first[seg_of])
    px = cur[idx].astype(np.int32)
    pv = np.concatenate(([0], px[:-1]))
    start = np.zeros(px.size, bool)
    start[first] = True
    # Repeats of the pixel before (the decoder starts each frame at 0), in
    # runs split at segment starts, one op per 62.
    same = px == pv
    rstart = same & (~np.concatenate(([False], same[:-1])) | start)
    rid = np.cumsum(rstart)
    rlen = np.bincount(rid[same], minlength=rid.max() + 1) if same.any() else np.zeros(1, np.int64)
    rpos = np.zeros(px.size, np.int64)
    if same.any():
        rfirst = np.flatnonzero(rstart)
        rpos[same] = np.arange(px.size)[same] - rfirst[rid[same] - 1]
    run_op = same & (rpos % 62 == 0)
    run_n = np.minimum(62, rlen[rid] - rpos)
    # colour differences for the other pixels
    r, g, b = px >> 11, (px >> 5) & 63, px & 31
    pr, pg, pb = pv >> 11, (pv >> 5) & 63, pv & 31
    dg = _wrap(g - pg, 6)
    h = dg >> 1
    dr = _wrap(r - pr - h, 5)
    db = _wrap(b - pb - h, 5)
    d1 = (dg >= -4) & (dg <= 3) & (dr >= -2) & (dr <= 1) & (db >= -2) & (db <= 1)
    d2 = (dr >= -8) & (dr <= 7) & (db >= -8) & (db <= 7)
    new = ~same
    sz = np.where(new, np.where(d1, 1, np.where(d2, 2, 3)), np.where(run_op, 1, 0))
    # segment headers: skip from the previous segment's end (0 for the first)
    skip = np.concatenate(([0], ss[1:] - se[:-1]))
    vs, ls = _varints(skip)
    vc, lc = _varints(cnt)
    hsz = ls + lc
    # layout: header k goes right before pixel first[k]
    tot_px = np.cumsum(sz) - sz                      # bytes of ops before pixel
    hdr_before = np.cumsum(hsz)                       # header bytes up to seg k
    off_px = tot_px + hdr_before[seg_of]
    off_hdr = tot_px[first] + hdr_before - hsz
    out = np.zeros(int(sz.sum() + hsz.sum()), np.uint8)
    for j in range(3):
        m = ls > j
        out[off_hdr[m] + j] = vs[m, j]
        m = lc > j
        out[off_hdr[m] + ls[m] + j] = vc[m, j]
    o = off_px
    m = new & d1
    out[o[m]] = ((dg[m] + 4) << 4) | ((dr[m] + 2) << 2) | (db[m] + 2)
    m = new & ~d1 & d2
    out[o[m]] = 0x80 | (dg[m] + 32)
    out[o[m] + 1] = ((dr[m] + 8) << 4) | (db[m] + 8)
    m = new & ~d1 & ~d2
    out[o[m]] = 0xFE
    out[o[m] + 1] = px[m] & 255
    out[o[m] + 2] = px[m] >> 8
    m = run_op
    out[o[m]] = 0xBF + run_n[m]
    return int(ss[0]), out.tobytes(), int(cnt.sum())


def decode_q565(buf, off, stream):
    """Reference decoder (for tests) for encode_q565 streams."""
    i, p, n = 0, off, len(stream)
    r = g = b = 0
    pix = 0

    def varint():
        nonlocal i
        v = sh = 0
        while True:
            c = stream[i]
            i += 1
            v |= (c & 127) << sh
            sh += 7
            if not c & 128:
                return v
    while i < n:
        p += varint()
        cnt = varint()
        while cnt > 0:
            c = stream[i]
            i += 1
            k = 1
            if c < 0xC0:
                if c < 0x80:
                    dg, dr, db = (c >> 4) - 4, ((c >> 2) & 3) - 2, (c & 3) - 2
                else:
                    d = stream[i]
                    i += 1
                    dg, dr, db = (c & 63) - 32, (d >> 4) - 8, (d & 15) - 8
                r = (r + dr + (dg >> 1)) & 31
                g = (g + dg) & 63
                b = (b + db + (dg >> 1)) & 31
                pix = (r << 11) | (g << 5) | b
            elif c < 0xFE:
                k = c - 0xBF
            else:
                pix = stream[i] | (stream[i + 1] << 8)
                i += 2
                r, g, b = pix >> 11, (pix >> 5) & 63, pix & 31
            buf[p:p + k] = pix
            p += k
            cnt -= k
    return buf


def decode_stream(buf, off, stream):
    """Reference decoder (for tests): applies `stream` to the flat array
    `buf` (uint8 or uint16 units) from unit offset `off`."""
    i, p, n, us = 0, off, len(stream), buf.itemsize
    dt = buf.dtype.newbyteorder("<")
    while i < n:
        op = stream[i]
        if op >= 0xC0:
            p += (((op & 63) << 8) | stream[i + 1]) + 1
            i += 2
        elif op >= 0x80:
            p += (op & 63) + 1
            i += 1
        elif op >= 0x40:
            m = (op & 63) + 3
            buf[p:p + m] = np.frombuffer(stream[i + 1:i + 1 + us], dt)[0]
            p += m
            i += 1 + us
        else:
            m = op + 1
            buf[p:p + m] = np.frombuffer(stream[i + 1:i + 1 + m * us], dt)
            p += m
            i += 1 + m * us
    return buf


def turbo_header(kind, off, length):
    """6-byte turbo header: kind, hi (bits 16-19 of offset and length),
    offset (u16 LE), length (u16 LE)."""
    hi = ((off >> 16) & 15) | (((length >> 16) & 15) << 4)
    return kind + bytes((hi,)) + struct.pack("<HH", off & 0xFFFF, length & 0xFFFF)


def turbo_message(cur, prev):
    """One turbo message for frame `cur` (flat uint8 array) against `prev`
    (None for a key frame): an 'F' header, then the stream. Returns
    (message, bytes_drawn); message is b"" if nothing changed."""
    off, stream, drawn = encode_stream(cur, prev)
    if not stream:
        return b"", 0
    return turbo_header(b"F", off, len(stream)) + stream, drawn


# --------------------------------------------------------------------------
# 2x2 vector quantisation ('V' frames; format in PIPDEC.c): changed 2x2
# blocks are sent as 1-byte indices into a codebook of 255 blocks, rebuilt
# every frame by k-means on the PC (warm-started from the last one) and sent
# inside the frame. With escape, blocks the codebook can't get within
# VQ_ESCAPE (0-255, any channel) of are sent raw: index 255 + 4 pixels.
# --------------------------------------------------------------------------
VQ_K = 255
VQ_ESCAPE = 48
VQ_TRAIN = 4000      # blocks the codebook is fitted on each frame
VQ_ITERS = 2


def rgb565_to_rgb(v):
    """RGB565 array -> (..., 3) RGB, int32 0-255."""
    v = v.astype(np.int32)
    return np.stack([((v >> 11) & 31) * 255 // 31, ((v >> 5) & 63) * 255 // 63,
                     (v & 31) * 255 // 31], -1)


class VQCoder:
    """Keeps the codebook between frames (warm start), so each frame needs
    only a couple of k-means passes."""

    def __init__(self):
        self.cb = None                       # (VQ_K, 12) float32 RGB
        self.rng = np.random.default_rng(1)

    def _assign(self, x, cb):
        """Nearest codebook entry for each row of x: |x-c|^2 = |x|^2 -
        2x.c + |c|^2, and |x|^2 is the same for every c. In cache-sized
        chunks, in place: the whole distance table would be ~40 MB."""
        cn = (cb * cb).sum(1).astype(np.float32)
        cbt = np.ascontiguousarray((-2.0 * cb.T).astype(np.float32))
        out = np.empty(len(x), np.intp)
        d = np.empty((2048, len(cb)), np.float32)
        for i in range(0, len(x), 2048):
            xs = x[i:i + 2048]
            dd = d[:len(xs)]
            np.matmul(xs, cbt, out=dd)
            dd += cn
            out[i:i + 2048] = np.argmin(dd, 1)
        return out

    def fit(self, x):
        k = VQ_K
        n = len(x)
        if self.cb is None:
            self.cb = x[self.rng.choice(n, k, replace=n < k)].copy()
        tr = x if n <= VQ_TRAIN else x[self.rng.choice(n, VQ_TRAIN, replace=False)]
        for _ in range(VQ_ITERS):
            a = self._assign(tr, self.cb)
            cnt = np.bincount(a, minlength=k).astype(np.float32)
            sums = np.stack([np.bincount(a, weights=tr[:, j], minlength=k)
                             for j in range(12)], 1).astype(np.float32)
            live = cnt > 0
            self.cb[live] = sums[live] / cnt[live, None]
            dead = np.flatnonzero(~live)
            if dead.size:
                self.cb[dead] = tr[self.rng.choice(len(tr), dead.size)]


def encode_vq(cur, prev, coder, escape):
    """'V' frame body for frame `cur` against `prev` (both (H, W) uint16
    RGB565, `prev` = what the Pip-Boy shows, None for a key frame).
    Returns (start block, body bytes, pixels drawn, shown frame)."""
    H, W = cur.shape
    bh, bw = H // 2, W // 2
    blk = cur.reshape(bh, 2, bw, 2).transpose(0, 2, 1, 3).reshape(-1, 4)
    if prev is None:
        changed = np.ones(bh * bw, bool)
        shown = np.zeros_like(blk)
    else:
        shown = prev.reshape(bh, 2, bw, 2).transpose(0, 2, 1, 3).reshape(-1, 4).copy()
        changed = (blk != shown).any(1)
    idx = np.flatnonzero(changed)
    if not idx.size:
        return 0, b"", 0, prev
    x = rgb565_to_rgb(blk[idx]).reshape(idx.size, 12).astype(np.float32)
    coder.fit(x)
    c = np.clip(np.rint(coder.cb.reshape(VQ_K, 4, 3)), 0, 255).astype(np.int32)
    cbq = (((c[..., 0] >> 3) << 11) | ((c[..., 1] >> 2) << 5) | (c[..., 2] >> 3)).astype(np.uint16)
    cbf = rgb565_to_rgb(cbq).reshape(VQ_K, 12).astype(np.float32)
    a = coder._assign(x, cbf)
    rec = cbq[a]
    esc = np.zeros(idx.size, bool)
    if escape:
        err = np.abs(rgb565_to_rgb(rec).reshape(-1, 12) - x).max(1)
        esc = err > VQ_ESCAPE
        # At most the worst quarter of the blocks (noise or dither would
        # otherwise escape nearly everything and outgrow a raw frame).
        cap = idx.size // 4
        if esc.sum() > cap:
            esc[:] = False
            esc[np.argpartition(err, -cap)[-cap:]] = True if cap else False
            esc &= err > VQ_ESCAPE
        rec[esc] = blk[idx][esc]
    shown[idx] = rec
    # runs of changed blocks: skip (from the last run's end; 0 first), count
    e = np.flatnonzero(np.diff(np.concatenate(([0], changed.astype(np.int8), [0]))))
    rs, re_ = e[0::2], e[1::2]
    skip = np.concatenate(([0], rs[1:] - re_[:-1]))
    vs, ls = _varints(skip)
    vc, lc = _varints(re_ - rs)
    hsz = ls + lc
    isz = np.where(esc, 9, 1)
    run_of = np.repeat(np.arange(rs.size), re_ - rs)
    first = np.concatenate(([0], np.cumsum(re_ - rs)))[:-1]
    ibefore = np.cumsum(isz) - isz
    hbefore = np.cumsum(hsz)
    off_item = ibefore + hbefore[run_of]
    off_hdr = ibefore[first] + hbefore - hsz
    out = np.zeros(int(isz.sum() + hsz.sum()), np.uint8)
    for j in range(3):
        m = ls > j
        out[off_hdr[m] + j] = vs[m, j]
        m = lc > j
        out[off_hdr[m] + ls[m] + j] = vc[m, j]
    out[off_item] = np.where(esc, 255, a).astype(np.uint8)
    if esc.any():
        raw = blk[idx][esc].astype("<u2").view(np.uint8).reshape(-1, 8)
        oe = off_item[esc] + 1
        for j in range(8):
            out[oe + j] = raw[:, j]
    body = b"\x01" + cbq.astype("<u2").tobytes() + out.tobytes()
    shown2d = shown.reshape(bh, bw, 2, 2).transpose(0, 2, 1, 3).reshape(H, W)
    return int(rs[0]), body, int(idx.size * 4), shown2d


def decode_vq(screen, off, body):
    """Reference decoder (for tests): applies a 'V' body to `screen`
    ((H, W) uint16) starting at block `off`."""
    H, W = screen.shape
    bw = W // 2
    i = 1
    cb = np.zeros((256, 4), np.uint16)
    if body[0] == 1:
        cb[:VQ_K] = np.frombuffer(body[1:1 + VQ_K * 8], "<u2").reshape(VQ_K, 4)
        i += VQ_K * 8
    p = off
    n = len(body)

    def varint():
        nonlocal i
        v = sh = 0
        while True:
            c = body[i]
            i += 1
            v |= (c & 127) << sh
            sh += 7
            if not c & 128:
                return v
    while i < n:
        p += varint()
        cnt = varint()
        for _ in range(cnt):
            k = body[i]
            i += 1
            if k == 255:
                px = np.frombuffer(body[i:i + 8], "<u2")
                i += 8
            else:
                px = cb[k]
            r, c = divmod(p, bw)
            screen[2 * r, 2 * c:2 * c + 2] = px[:2]
            screen[2 * r + 1, 2 * c:2 * c + 2] = px[2:]
            p += 1
    return screen


def turbo_vq_message(cur, prev, coder, escape):
    """'V' turbo message for an RGB565 frame (H, W) against what the
    Pip-Boy shows. Returns (message, pixels drawn, shown frame)."""
    off, body, drawn, shown = encode_vq(cur, prev, coder, escape)
    if not body:
        return b"", 0, prev
    return turbo_header(b"V", off, len(body)) + body, drawn, shown


def turbo_q565_message(cur, prev):
    """As turbo_message, for RGB565 frames (flat uint16) as a 'Q' pixel
    stream (encode_q565, sent as an 'R' frame): about a third smaller, decoded on the Pip-Boy by
    PipStream 2.1+."""
    off, stream, drawn = encode_q565(cur, prev)
    if not stream:
        return b"", 0
    # Noise-like pictures can need more than the plain stream (2 bytes a
    # pixel): send those frames plain instead.
    if len(stream) >= 2 * drawn:
        return turbo_message(cur, prev)
    return turbo_header(b"R", off, len(stream)) + stream, drawn


def turbo_messages(encode, cur, prev, row):
    """Frame `cur` (flat, `row` units a row) against `prev` as a list of
    messages of at most about TURBO_MSG_MAX bytes, made by `encode`
    (turbo_message or turbo_q565_message). Usually one; a frame that could
    need more is cut into bands of whole rows. Returns (messages, drawn)."""
    n, size = cur.size, cur.itemsize
    changed = n if prev is None else int(np.count_nonzero(cur != prev))
    if changed * size <= TURBO_MSG_MAX * 9 // 10:
        msg, drawn = encode(cur, prev)
        return ([msg] if msg else []), drawn
    # Plain literals cost 1 byte per 64 units on top of the units themselves.
    rows = max(1, TURBO_MSG_MAX * 64 // ((64 * size + 1) * row))
    out, total = [], 0
    for a in range(0, n, rows * row):
        b = min(n, a + rows * row)
        msg, drawn = encode(cur[a:b], None if prev is None else prev[a:b])
        if msg:
            # The band's own offset becomes one in the whole frame.
            hi, off, _ = struct.unpack("<BHH", msg[1:6])
            out.append(turbo_header(msg[:1], (off | (hi & 15) << 16) + a,
                                    len(msg) - 6) + msg[6:])
            total += drawn
    return out, total


def merge_timing(row):
    """A turbo_send `done` callback for each message of a frame that adds
    their timing up in the log's `row`."""
    def done(t):
        if "write_ms" in row:
            for k in ("write_ms", "wait_ms", "idle_ms"):
                t[k] = round(row[k] + t[k], 1)
            t["turn_ms"] = row["turn_ms"]
        row.update(t)
    return done


# --------------------------------------------------------------------------
# Full colour (turbo only): the LCD's own RGB565, sent as a compressed
# pixel stream ('R') or as 2x2 vector quantisation ('V').
# --------------------------------------------------------------------------
COLOURS = ["Green (4 shades)", "Full colour (RGB565)", "Full colour, VQ + escape"]
COLOUR_BPP = {COLOURS[0]: 2, COLOURS[1]: 16, COLOURS[2]: 16}
# 2x2 vector quantisation, always with escape (see encode_vq): 2 = VQ +
# escape (1, plain VQ, was dropped: it shimmered on static detail like a
# taskbar and lost visible detail, for barely any less data)
COLOUR_VQ = {COLOURS[2]: 2}


def to565(rgb):
    rgb = rgb.astype(np.uint16)
    return ((rgb[..., 0] >> 3) << 11) | ((rgb[..., 1] >> 2) << 5) | (rgb[..., 2] >> 3)


def adjust_rgb(img, w, h, s):
    """Fit plus the Image tab's brightness/contrast/gamma/invert, in colour."""
    a = np.asarray(fit_image(img, w, h, s["fit"]))
    if s["contrast"] == 1.0 and s["brightness"] == 0.0 and s["gamma"] == 1.0 \
            and not s["invert"]:
        return a
    f = (a.astype(np.float32) - 128.0) * s["contrast"] + 128.0 + s["brightness"] * 255.0
    f = np.clip(f, 0, 255)
    if s["gamma"] != 1.0:
        f = 255.0 * (f / 255.0) ** (1.0 / s["gamma"])
    if s["invert"]:
        f = 255.0 - f
    return f.astype(np.uint8)


# Colour tolerance: a pixel whose colour on the Pip-Boy is already within
# the tolerance of its new colour is not resent, so noise, grain and slow
# fades in still areas cost nothing. Darker colours get a smaller tolerance
# (the eye sees dark differences most), and a band of HOLD_BAND rows moving
# down the screen is always sent exactly, so whatever was held back is
# cleaned up within 320 / HOLD_BAND frames.
HOLD_BAND = 20


def hold_close(cur, prev, shown, target, tol, band):
    """Units of `cur` (h, w) to send, with those that still look right kept
    as `prev`. `shown` is the RGB565 the Pip-Boy shows for `prev`, `target`
    the new frame's RGB565 (both (h, w) uint16); rows band..band+HOLD_BAND-1
    are never held. Colours compare per channel on a 0-255 scale; the limit
    is tol * (0.3 + 0.7 * brightest channel / 255)."""
    a = target.astype(np.int32)
    b = shown.astype(np.int32)
    ar = (a >> 11) << 3
    ag = ((a >> 5) & 63) << 2
    ab = (a & 31) << 3
    d = np.abs(ar - ((b >> 11) << 3))
    np.maximum(d, np.abs(ag - (((b >> 5) & 63) << 2)), out=d)
    np.maximum(d, np.abs(ab - ((b & 31) << 3)), out=d)
    mx = np.maximum(np.maximum(ar, ag), ab)
    keep = d * 2550 <= tol * (765 + 7 * mx)
    keep[band:band + HOLD_BAND] = False
    return np.where(keep, prev, cur)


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
        self.has_col = False   # ... and colour (RGB565)
        self.has_rq = False    # ... and compressed RGB565 ('R' frames)
        self.has_vq = False    # ... and 2x2 VQ ('V' frames)
        self.dec_where = ""    # "FLASH" or "RAM": where its decoder runs
        self.turbo = False     # streaming in turbo mode now
        self.credit = False    # holding a turbo credit (must answer it)
        self.credit_t = 0.0    # when it arrived
        self.credit_pc = 0.0   # ... by perf_counter, for the debug log
        self.sent_pc = None    # when the last answer finished writing
        self.sessions = 0      # turbo sessions ended (0xA6 seen)
        # Turbo sender thread (see _turbo_run): one message slot, filled by
        # turbo_send, emptied when a credit takes it.
        self.tx_cond = threading.Condition()
        self.tx_slot = None    # (message, queued perf_counter, done callback)
        self.tx_quit = False
        self.tx_err = None     # exception that stopped the sender
        self.tx_thread = None
        # Turbo reader thread (see _turbo_read): timestamps every credit the
        # moment it arrives, while the sender may still be inside write().
        self.creds = collections.deque()   # arrival times (perf_counter)
        self.rx_run = False
        self.rx_thread = None
        self.rx_text = bytearray()         # recent non-credit bytes
        # Pause timing the decoder sends at the start of each session
        # ("PS jsgap end start"): (perf_counter, JS ms, hand-back ms,
        # start ms) per session, PipStream 2.1+.
        self.ps_log = collections.deque(maxlen=20000)
        self.ps_buf = b""
        # Speed of recent big messages (KB/s), and the one in progress as
        # (start, bytes): see link_speed().
        self.rates = collections.deque(maxlen=60)
        self.rate_msg = None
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
        self.has_col = self.ask("!!Pip.CURRENT.co", "CO") == "true"
        self.has_rq = self.ask("!!Pip.CURRENT.rq", "RQ") == "true"
        self.has_vq = self.ask("!!Pip.CURRENT.vq", "VQ") == "true"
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

    def start(self, geom, defer, compressed=False, turbo=False, bpp=2, vq=0):
        w, h, s, x, y = geom
        self.turbo_stop()
        self.inflight = 0
        self.rx.clear()
        self.pkt_bad = 0
        self.ser.reset_input_buffer()
        self.js("Pip.CURRENT.cfg({W:%d,H:%d,S:%r,X:%d,Y:%d,D:%d,C:%d,T:%d,"
                "B:%d,L:%d,VQ:%d})"
                % (w, h, float(s), x, y, 1 if defer else 0,
                   1 if compressed else 0, 1 if turbo else 0, bpp,
                   TURBO_SESSION_MS, 1 if vq else 0))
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
        d = re.search(rb"DEC (FLASH|RAM)", buf)
        self.dec_where = d.group(1).decode() if d else ""
        self.turbo = turbo
        self.credit = False
        if turbo:
            self.rx = bytearray(buf[m.end():])  # may already hold a credit
            self.tx_slot = None
            self.tx_quit = False
            self.tx_err = None
            self.sent_pc = None
            self.rate_msg = None
            self.creds.clear()
            self.rx_text = bytearray()
            self.rx_run = True
            self.rx_thread = threading.Thread(target=self._turbo_read,
                                              daemon=True)
            self.rx_thread.start()
            self.tx_thread = threading.Thread(target=self._turbo_run,
                                              daemon=True)
            self.tx_thread.start()
        else:
            self.inflight -= buf[m.end():].count(b"K")

    # --- turbo transport --------------------------------------------------
    def _turbo_read(self):
        """Reader thread: takes everything the Pip-Boy sends during turbo,
        queues each credit with its arrival time, counts session ends and
        stops turbo on a TURBO ERR line."""
        CR, END = bytes((TURBO_CREDIT,)), bytes((TURBO_END,))
        buf = self.rx
        self.rx = bytearray()
        try:
            while self.rx_run:
                if not buf:
                    buf = bytearray(self.ser.read(self.ser.in_waiting or 1))
                    if not buf:
                        continue
                now = time.perf_counter()
                n = buf.count(CR)
                text = bytes(buf).replace(CR, b"")
                buf = bytearray()
                self.sessions += text.count(END)
                text = text.replace(END, b"")
                self.rx_text = (self.rx_text + text)[-600:]
                self.ps_buf += text
                while b"\n" in self.ps_buf:
                    line, _, self.ps_buf = self.ps_buf.partition(b"\n")
                    m = re.search(rb"PS (\d+) (\d+) (\d+)"
                                  rb"(?: (\d+) (\d+) (\d+) (\d+))?", line)
                    if m:
                        # (time, JS gap ms, hand-back ms, start ms, and
                        # for the session before: ms waiting for USB data,
                        # length ms, packets, packets already waiting)
                        x = [int(v) if v else 0 for v in m.groups()]
                        self.ps_log.append((now, x[0] / 10.0, x[1] / 1000.0,
                                            x[2] / 1000.0, x[3] / 1000.0,
                                            x[4] / 1000.0, x[5], x[6]))
                self.ps_buf = self.ps_buf[-200:]
                self._turbo_check(bytes(self.rx_text))
                if n:
                    with self.tx_cond:
                        self.creds.extend([now] * n)
                        self.tx_cond.notify_all()
        except Exception as e:
            self.tx_err = e
            with self.tx_cond:
                self.tx_cond.notify_all()

    def _turbo_pump(self, timeout):
        """Waits up to `timeout` s for a credit from the reader thread.
        Returns True while a credit is held. Raises if turbo failed."""
        if self.credit:
            return True
        end = time.perf_counter() + timeout
        with self.tx_cond:
            while not self.creds and self.tx_err is None:
                left = end - time.perf_counter()
                if left <= 0:
                    break
                self.tx_cond.wait(min(left, 0.01))
            if self.tx_err is not None:
                raise self.tx_err
            if not self.creds:
                return False
            arrived = self.creds.popleft()
        self.credit = True
        self.credit_pc = arrived
        self.credit_t = time.time() - (time.perf_counter() - arrived)
        return True

    def _turbo_answer(self, msg):
        self.credit = False
        # The credit being answered came when the message before it had been
        # received and drawn. (write() returning says less: Linux buffers.)
        if self.rate_msg:
            t, n = self.rate_msg
            if self.credit_pc > t:
                self.rates.append(n / 1024.0 / (self.credit_pc - t))
        self.rate_msg = ((time.perf_counter(), len(msg))
                         if len(msg) >= LINK_MIN_BYTES else None)
        self.ser.write(msg)

    def link_speed(self):
        """(KB/s, starved) for the USB link in turbo, or None until enough
        big messages were sent. KB/s is the upper quartile, so pauses between
        sessions don't count against the port. `starved` is the share of its
        session time the Pip-Boy spent waiting for data in the middle of a
        frame: high means the link is the limit, low that the Pip-Boy is
        (busy drawing). None if the holotape doesn't report it."""
        r = sorted(self.rates)
        if len(r) < LINK_SAMPLES:
            return None
        ps = [x for x in list(self.ps_log)[-40:] if x[5] > 0 and x[6] > 0]
        length = sum(x[5] for x in ps)
        return (r[len(r) * 3 // 4],
                sum(x[4] for x in ps) / length if length else None)

    def _turbo_check(self, text):
        m = re.search(rb"TURBO ERR (-?\d+)|Uncaught[^\r\n]*", text)
        if m:
            self.turbo = False
            raise DeviceError("The Pip-Boy's turbo USB session failed (%s).\n"
                              "Untick Turbo USB to use packets instead."
                              % m.group(0).decode("latin1"))

    # The sender thread owns the serial port while turbo runs. It answers
    # each credit the moment it arrives, with the queued message, or with
    # TURBO_NONE once the credit has waited TURBO_IDLE_ANSWER s, so the
    # streamer can capture and encode the next frame while this one is still
    # going over USB.
    def _turbo_run(self):
        quit_t = None
        try:
            while True:
                if not self.credit and not self._turbo_pump(0.02):
                    if self.tx_quit:
                        quit_t = quit_t or time.time()
                        if time.time() - quit_t > 2:
                            return          # Pip-Boy no longer asking
                    continue
                with self.tx_cond:
                    while self.tx_slot is None and not self.tx_quit:
                        if time.time() - self.credit_t >= TURBO_IDLE_ANSWER:
                            break
                        self.tx_cond.wait(0.002)
                    item, self.tx_slot = self.tx_slot, None
                    quit = self.tx_quit
                    self.tx_cond.notify_all()
                if quit:
                    self._turbo_answer(TURBO_QUIT)
                    return
                if item is None:
                    self._turbo_answer(TURBO_NONE)
                    self.sent_pc = None
                    continue
                msg, queued, done = item
                t1 = time.perf_counter()
                turn = (None if self.sent_pc is None
                        else (self.credit_pc - self.sent_pc) * 1000)
                self._turbo_answer(msg)
                self.sent_pc = time.perf_counter()
                if done:
                    done({
                        "t": self.sent_pc,
                        # USB transfer + drawing: the Pip-Boy decodes as it
                        # receives, holding USB off while it draws.
                        "write_ms": round((self.sent_pc - t1) * 1000, 1),
                        # message ready, waiting for the Pip-Boy to ask
                        "wait_ms": round(max(0.0, t1 - queued) * 1000, 1),
                        # Pip-Boy asking, waiting for the PC's message
                        "idle_ms": round(max(0.0, queued - self.credit_pc)
                                         * 1000, 1),
                        # last write end -> this credit's arrival
                        # (negative: it arrived before write() returned;
                        # large: a gap between turbo sessions)
                        "turn_ms": "" if turn is None else round(turn, 1),
                    })
        except Exception as e:  # reported by the next turbo_send/turbo_idle
            self.tx_err = e
            with self.tx_cond:
                self.tx_cond.notify_all()

    def _turbo_raise(self):
        e = self.tx_err
        if e is not None:
            raise e if isinstance(e, DeviceError) else DeviceError(
                "Turbo sender failed: %s: %s" % (type(e).__name__, e))

    def turbo_wait_free(self, timeout=5.0):
        """Waits until the sender can take another message (the previous
        one is on its way), so the next frame is captured as late as
        possible."""
        end = time.time() + timeout
        with self.tx_cond:
            while self.tx_slot is not None and self.tx_err is None:
                if time.time() > end:
                    raise DeviceError("The Pip-Boy stopped answering (turbo).")
                self.tx_cond.wait(0.05)
        self._turbo_raise()

    def turbo_send(self, msg, done=None):
        """Queues one message for the next credit; returns its size. `done`
        is called from the sender thread with timing once it is written."""
        self.turbo_wait_free()
        with self.tx_cond:
            self.tx_slot = (msg, time.perf_counter(), done)
            self.tx_cond.notify_all()
        return len(msg)

    def turbo_idle(self):
        """Nothing new to send: the sender answers credits by itself, so
        this only reports a failure."""
        self._turbo_raise()

    def turbo_stop(self):
        """Ends turbo mode cleanly: the sender answers the next credit with
        quit, then wait for the Pip-Boy to print TURBO OFF."""
        if not self.turbo:
            return
        self.turbo = False
        t = self.tx_thread
        if t is not None:
            with self.tx_cond:
                self.tx_quit = True
                self.tx_cond.notify_all()
            t.join(4)
            self.tx_thread = None
            end = time.time() + 2
            while (self.tx_err is None and b"TURBO OFF" not in self.rx_text
                   and time.time() < end):
                time.sleep(0.01)
        self.rx_run = False
        if self.rx_thread is not None:
            self.rx_thread.join(1)
            self.rx_thread = None
        self.credit = False
        self.creds.clear()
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
        self.log = None           # list of per-frame dicts while recording

    def run(self):
        grabber = threading.Thread(target=self.guard,
                                   args=(self.capture_loop,), daemon=True)
        grabber.start()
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
        """Captures and processes frames while the main loop is sending, so
        the USB link is not idle during capture. On demand: one frame
        ahead, then the next grab starts when that one is taken, so frames
        are fresh when picked up and none are captured just to be dropped.
        A frame left waiting longer than a capture takes (the link is
        slower for a while) is replaced by a fresh one."""
        last_img, last_t = None, 0.0   # last captured picture (fast capture)
        cap.recheck()                  # HDR may have been switched since
        while self.running:
            with self.cond:
                while (self.running and self.latest is not None
                       and time.perf_counter() - self.latest[-1]
                       < self.latest[-2]):
                    self.cond.wait(0.005)
            if not self.running:
                break
            s = dict(self.settings)
            src = s["source"]
            if src is None:
                time.sleep(0.2)
                continue
            geom = GEOM
            t0 = time.perf_counter()
            img = cap.capture(src, s["direct"], s["fastcap"], s["fit"])
            if img is cap.UNCHANGED:
                # Nothing new on screen. Look again soon; ~10 times a second
                # reuse the last picture anyway, so tolerance's rolling exact
                # band keeps cleaning up what it held back.
                if last_img is None or time.perf_counter() - last_t < 0.1:
                    time.sleep(0.004)
                    continue
                img = last_img
            if img is not None:
                last_img, last_t = img, time.perf_counter()
            if img is None:
                self.on_stats({"msg": "Source not available (closed or "
                               "minimised?)"})
                time.sleep(0.5)
                continue
            t1 = time.perf_counter()
            bpp = COLOUR_BPP.get(s["colour"], 2)
            w, h = geom[0], geom[1]
            if bpp == 2:
                levels = process(img, w, h, s)
                packed = pack(levels)
                self.preview = (levels, geom)
                t565 = None
            else:
                rgb = adjust_rgb(img, w, h, s)
                packed = t565 = to565(rgb)
                if s["colour"] not in COLOUR_VQ:   # VQ: the sender shows its result
                    self.preview = (rgb & np.array([0xF8, 0xFC, 0xF8], np.uint8), geom)
            t2 = time.perf_counter()
            with self.cond:
                # last two: how long this capture took (s), when it was ready
                self.latest = (packed, s, (t1 - t0) * 1000, (t2 - t1) * 1000,
                               bpp, t565, t0, t2 - t0, t2)
                self.captured.append(time.time())
                self.cond.notify_all()
            if s["maxfps"]:
                spare = 1.0 / s["maxfps"] - (time.perf_counter() - t0)
                if spare > 0:
                    time.sleep(spare)

    def loop(self):
        cur_cfg = None
        prev = None
        last_key = 0.0
        resends = 0        # frames resent in full after a failed packet
        band = 0           # colour tolerance: next always-exact row band
        hist = []          # (time, payload bytes, wire bytes, rows, height)
        while self.running:
            # In turbo, take the next capture only once the sender is free,
            # so it is as fresh as possible and encodes while the previous
            # frame is still going over USB.
            if cur_cfg and cur_cfg[3] and self.dev.turbo:
                self.dev.turbo_wait_free()
            with self.cond:
                if self.latest is None:
                    self.cond.wait(0.02)
                item = self.latest
                self.latest = None
                self.cond.notify_all()      # the capture thread grabs the next
            picked = time.perf_counter()
            if not self.running:
                break
            if item is None:
                # No new frame yet (in turbo the sender answers credits by
                # itself; this only picks up a failure).
                if cur_cfg and cur_cfg[3]:
                    self.dev.turbo_idle()
                continue
            packed, s, cap_ms, proc_ms, bpp, t565, grab_t, _, ready_t = item
            geom = GEOM
            w, h = geom[0], geom[1]
            comp = s["compress"] and self.dev.has_d
            turbo = comp and s["turbo"] and self.dev.has_tb
            if bpp != 2 and not (turbo and self.dev.has_col):
                raise DeviceError(
                    "Colour needs Compressed stream and Turbo USB ticked, and "
                    "PipStream 2.1 or later on the Pip-Boy." if self.dev.has_col
                    else "The PipStream on the Pip-Boy has no colour support.\n"
                    "Update it (2.1 or later), or pick Green.")
            vq = COLOUR_VQ.get(s["colour"], 0) if bpp == 16 else 0
            if vq and not (turbo and self.dev.has_vq):
                raise DeviceError(
                    "VQ needs Turbo USB and the latest PipStream holotape "
                    "(reinstall it), or pick another colour mode.")
            cfg = (geom, s["defer"] and not comp, comp, turbo, bpp, vq)
            self.dev.window = s["window"]
            if cfg != cur_cfg:
                self.dev.drain()
                self.dev.start(geom, cfg[1], comp, turbo, bpp, vq)
                cur_cfg = cfg
                prev = None
                coder = VQCoder()

            t2 = time.perf_counter()
            now = time.time()
            key = (prev is None or not s["delta"]
                   or (s["keyframe"] and now - last_key >= s["keyframe"]))
            if key:
                last_key = now
            row_bytes = w if bpp == 16 else w * bpp // 8   # units per row
            payload = wire = rows = 0
            row = {} if self.log is not None else None
            done = merge_timing(row) if row is not None else None
            te0 = time.perf_counter()
            enc_ms = 0.0
            if turbo and bpp != 2 and not key and s["tolerance"]:
                packed = hold_close(packed, prev, prev, t565, s["tolerance"], band)
                band = (band + HOLD_BAND) % h
            rq = (turbo and bpp == 16 and not vq and s["rgbq"]
                  and self.dev.has_rq)
            shown = packed                 # what the Pip-Boy will show
            if turbo and vq:
                msg, drawn, shown = turbo_vq_message(
                    packed, None if key else prev, coder, vq == 2)
                if msg:
                    self.preview = (rgb565_to_rgb(shown).astype(np.uint8), geom)
                bands = [msg] if msg else []
            elif turbo:
                bands, drawn = turbo_messages(
                    turbo_q565_message if rq else turbo_message,
                    packed.reshape(-1), None if key else prev.reshape(-1),
                    row_bytes)
            if turbo:
                enc_ms = (time.perf_counter() - te0) * 1000
                for msg in bands:
                    wire += self.dev.turbo_send(msg, done)
                    payload += len(msg)
                if not bands:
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
            prev = shown
            t3 = time.perf_counter()
            log = self.log
            if log is not None and row is not None and payload:
                # The sender fills in t and its timing when the frame is
                # written (later, in turbo); until then t is now.
                row.update({
                    "mode": bpp, "tol": s["tolerance"] if bpp != 2 else 0,
                    "turbo": int(turbo), "key": int(key),
                    "rq": int(rq), "vq": vq,
                    "bytes": payload,
                    "drawn_pct": round(100.0 * rows / h, 1),
                    "cap_ms": round(cap_ms, 1), "proc_ms": round(proc_ms, 1),
                    "enc_ms": round(enc_ms, 1),
                    "queue_ms": round((t3 - t2) * 1000 - enc_ms, 1),
                    # capture ready -> taken by the sender loop
                    "age_ms": round((picked - ready_t) * 1000, 1),
                    # screen grab started (perf_counter), for the lag
                    "grab_t": grab_t,
                    "sessions": self.dev.sessions,
                })
                row.setdefault("t", time.perf_counter())
                log.append(row)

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
                "bpp": bpp,
                "rq": rq,
                "vq": vq,
            })


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
def _spread(values):
    a = np.array([v for v in values if v != ""], float)
    if not a.size:
        return "-"
    return "avg %.1f  median %.1f  p90 %.1f  max %.1f" % (
        a.mean(), np.median(a), np.percentile(a, 90), a.max())


def usb_lines(ps):
    """How the Pip-Boy spent its turbo sessions receiving: starved for data
    (the PC/USB side is the limit) or never waiting with packets queued
    (the Pip-Boy is, and the host's packets get refused and resent)."""
    ps = [x for x in ps if len(x) > 7 and x[5] > 0 and x[6] > 0]
    if not ps:
        return "USB receive: no data from the Pip-Boy (needs the latest PIPDEC.bin)"
    wait = sum(x[4] for x in ps)
    length = sum(x[5] for x in ps)
    pk = sum(x[6] for x in ps)
    ready = sum(x[7] for x in ps)
    return "\n".join([
        "USB receive (%d sessions, %d packets):" % (len(ps), pk),
        "  waiting for USB data: %.1f%% of session time (%.0f of %.0f ms)"
        % (100 * wait / length, wait, length),
        "  packets already waiting when asked for: %.0f%%" % (100 * ready / pk),
        "  session average: %.0f KB/s in 64-byte packets" % (pk * 64 / length),
    ])


def pause_lines(rows, ps):
    """Breakdown of the pauses between turbo sessions: what the PC sees
    (a credit arriving long after the last write) against the Pip-Boy's own
    timing of each part."""
    turn = [r.get("turn_ms") for r in rows[1:]]
    pc = [t for t in turn if t not in (None, "") and t > 10]
    ps = [x for x in ps if x[1] > 0]       # the first session has no gap
    if not ps:
        return "Pauses between sessions: no timing from the Pip-Boy (needs PipStream 2.1+)"
    # Back-to-back sessions (Espruino not run in between) against yields
    # to Espruino; the PC only sees the long ones (> 10 ms) as pauses.
    short = [x for x in ps if x[1] <= 10]
    long_ = [x for x in ps if x[1] > 10]
    avg = lambda v: sum(v) / len(v) if v else 0.0  # noqa: E731
    lines = ["Pauses between turbo sessions (%d):" % len(ps),
             "  back to back (%d): %s" % (len(short), _spread(
                 [x[1] + x[2] + x[3] for x in short]))]
    if long_:
        js = [x[1] for x in long_]
        end = [x[2] for x in long_]
        start = [x[3] for x in long_]
        lines += [
            "  yields to Espruino (%d):" % len(long_),
            "    seen by the PC:          %s" % _spread(pc),
            "    Espruino between them:   %s" % _spread(js),
            "    decoder hand-back (end): %s" % _spread(end),
            "    decoder start (to credit): %s" % _spread(start),
            "    unaccounted (PC - parts): avg %.1f ms" % (
                avg(pc) - avg(js) - avg(end) - avg(start)),
        ]
    dur = rows[-1]["t"] - rows[0]["t"]
    if dur > 0:
        lost = (sum(x[1] + x[2] + x[3] for x in short) / 1000 + sum(pc) / 1000)
        lines.append("  share of the time: %.1f%%" % (100 * lost / dur))
    return "\n".join(lines)


def log_summary(rows, s, dev, ps=()):
    """Plain-text summary of a debug recording (rows from Streamer.log). The
    first row only marks the start: intervals and sizes use the rest."""
    body = rows[1:]
    dur = rows[-1]["t"] - rows[0]["t"]
    total = sum(r["bytes"] for r in body)
    names = {2: "Green (4 shades)", 16: "RGB565", 18: "RGB565 VQ + escape"}
    col = lambda k: [r.get(k, "") for r in body]  # noqa: E731
    return "\n".join([
        "PipStream debug log, %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "Mode %s | RGB565 compressed %s | tolerance %s | "
        "turbo %s | dither %s | max capture fps %s" % (
            ", ".join(names.get(m, str(m)) for m in sorted(
                {r["mode"] + (r.get("vq") or 0) for r in rows})),
            "/".join(sorted({"on" if r.get("rq") else "off" for r in rows})),
            "/".join(str(t) for t in sorted({r["tol"] for r in rows})),
            "on" if rows[-1]["turbo"] else "off", s.get("dither"),
            s.get("maxfps")),
        "Capture: %s" % cap.CAPTURE_PATH,
        "Holotape: compressed %s, turbo %s, colour %s, decoder runs from %s" % (
            dev.has_d, dev.has_tb, dev.has_col, dev.dec_where or "?")
        if dev else "Holotape: ?",
        "Duration %.1f s, %d frames: %.1f fps (frames that changed something)"
        % (dur, len(body), len(body) / dur if dur else 0),
        "Data %.1f KB/s" % (total / dur / 1024 if dur else 0),
        "Frame KB:            %s" % _spread([b / 1024 for b in col("bytes")]),
        "Frame interval ms:   %s" % _spread(
            np.diff([r["t"] for r in rows]) * 1000),
        "Screen changed %%:    %s" % _spread(col("drawn_pct")),
        "Write ms (USB+draw): %s" % _spread(col("write_ms")),
        "Frame waited for Pip-Boy ms: %s" % _spread(col("wait_ms")),
        "Pip-Boy waited for PC ms:    %s" % _spread(col("idle_ms")),
        "Next credit vs write end ms: %s" % _spread(col("turn_ms")),
        "  (negative: the Pip-Boy asked before write() returned)",
        "PC capture ms:       %s" % _spread(col("cap_ms")),
        "PC process ms:       %s" % _spread(col("proc_ms")),
        "PC encode ms:        %s" % _spread(col("enc_ms")),
        "PC queue wait ms:    %s" % _spread(col("queue_ms")),
        "Frame age at pickup ms:      %s" % _spread(col("age_ms")),
        "Capture to fully sent ms:    %s" % _spread(col("lag_ms")),
        pause_lines(rows, ps),
        usb_lines(ps),
        "Full refreshes %d, turbo sessions %d" % (
            sum(col("key")),
            rows[-1]["sessions"] - rows[0]["sessions"]),
    ])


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
        # Fixed size (always STATS_LINES lines, wrapped to the preview's
        # width), so changing numbers or notes never resize the window and
        # shift the settings sideways.
        self.stats_var = tk.StringVar(value=self.pad_stats("Not connected."))
        ttk.Label(left, textvariable=self.stats_var, justify="left",
                  font=FONT_MONO, wraplength=480).pack(
            anchor="w", pady=(8, 0))
        # Under the preview so it is always on screen.
        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=(8, 0))
        self.go_btn = ttk.Button(btns, text="Start streaming",
                                 command=self.toggle_stream, state="disabled")
        self.go_btn.pack(side="left", fill="x", expand=True)
        self.rec_btn = ttk.Button(btns, text="Record log", width=16,
                                  command=self.toggle_record, state="disabled")
        self.rec_btn.pack(side="left", padx=(6, 0))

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
        self.conn_text = ""         # dev_status without the port's speed
        self.port_info = None       # usb_port_info() of the connected port
        self.warned_ports = set()   # ports already warned about as slow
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
        # Both options exist only where the platform capture supports them
        # (cap.HAS_*); the variables are kept either way for sync().
        self.direct_var = tk.BooleanVar(value=False)
        if cap.HAS_DIRECT:
            ttk.Checkbutton(srcf, text="Capture window directly (works when "
                            "covered; some apps show blank)",
                            variable=self.direct_var, command=self.sync).grid(
                row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.fastcap_var = tk.BooleanVar(value=True)
        if cap.HAS_FAST:
            ttk.Checkbutton(srcf, text="Fast capture (Desktop Duplication; "
                            "untick if the picture looks wrong)",
                            variable=self.fastcap_var, command=self.sync).grid(
                row=3, column=0, columnspan=2, sticky="w")

        # Output
        outf = ttk.LabelFrame(tab_stream, text="Output", padding=6)
        outf.pack(fill="x", pady=(8, 0))
        self.fit_var = tk.StringVar(value=FITS[0])
        ttk.Label(outf, text="Resolution").grid(row=0, column=0, sticky="w")
        ttk.Label(outf, text="480x320 (full screen)").grid(
            row=0, column=1, sticky="w")
        self.combo(outf, 1, "Fit", self.fit_var, FITS, 34)
        self.colour_var = tk.StringVar(value=COLOURS[0])
        self.combo(outf, 2, "Colours", self.colour_var, COLOURS, 34)
        self.compress_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(outf, text="Compressed stream (fastest)",
                        variable=self.compress_var, command=self.sync).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.turbo_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(outf, text="Turbo USB (native receive, with compressed)",
                        variable=self.turbo_var, command=self.sync).grid(
            row=4, column=0, columnspan=2, sticky="w")
        self.rgbq_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(outf, text="Compress RGB565 (about 1/3 less data)",
                        variable=self.rgbq_var, command=self.sync).grid(
            row=5, column=0, columnspan=2, sticky="w")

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
        self.tol_var = tk.IntVar(value=0)
        self.spin(imgf, 5, "Colour tolerance (0 = exact)", self.tol_var, 0, 40)
        self.note(imgf, 6, "Colour modes only: pixels already this close to "
                  "their new colour are not resent. Higher is faster but "
                  "blotchier.")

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
        self.fps_var = tk.IntVar(value=0)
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
        self.note(dbg, 11, "0: capture each frame as the last one is taken "
                  "(fastest, freshest). A limit saves PC CPU, e.g. while "
                  "gaming on a laptop.")
        self.line_var = tk.StringVar(value=LINE_SIZES[0])
        self.combo(dbg, 12, "Max bytes per line", self.line_var, LINE_SIZES, 8)
        self.note(dbg, 13, "Row mode only: largest single send. Lower it if "
                  "the Pip-Boy reports low memory.")

        for v in (self.fit_var, self.dither_var, self.line_var, self.colour_var):
            v.trace_add("write", lambda *a: self.sync())
        for v in (self.bright_var, self.contrast_var, self.gamma_var,
                  self.gap_var, self.key_var, self.window_var, self.fps_var,
                  self.tol_var):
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
        ttk.Label(parent, text=text, foreground="#666", font=FONT_SMALL,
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
        self.tol_var.set(0)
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
            "fastcap": self.fastcap_var.get(),
            "fit": self.fit_var.get(),
            "dither": self.dither_var.get(),
            "brightness": num(self.bright_var, 0.0),
            "contrast": num(self.contrast_var, 1.0),
            "gamma": max(0.1, num(self.gamma_var, 1.0)),
            "invert": self.invert_var.get(),
            "tolerance": min(40, max(0, num(self.tol_var, 0))),
            "delta": self.delta_var.get(),
            "compress": self.compress_var.get(),
            "turbo": self.turbo_var.get(),
            "colour": self.colour_var.get(),
            "rgbq": self.rgbq_var.get(),
            "defer": self.defer_var.get(),
            "gap": max(0, num(self.gap_var, 2)),
            "keyframe": max(0, num(self.key_var, 10)),
            "window": min(4, max(1, num(self.window_var, 2))),
            "maxfps": max(0, num(self.fps_var, 0)),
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

    def port_error(self, port, e):
        """Shows why the port could not be used; on Linux/macOS, if the user
        lacks access to it, also which group grants it and the command,
        which is copied to the clipboard."""
        hint, cmd = port_access_hint(port)
        if cmd:
            self.root.clipboard_clear()
            self.root.clipboard_append(cmd)
        messagebox.showerror("PipStream", str(e) + hint)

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
            self.port_error(port, e)
            return
        self.conn_btn.config(text="Disconnect")
        if problem:
            self.dev_status.set(problem)
            self.go_btn.config(state="disabled")
        else:
            self.port_info = usb_port_info(port)
            self.conn_text = (
                "Connected to PipStream on %s" % port + (
                    ", USB bus %d" % self.port_info["bus"]
                    if self.port_info["bus"] else "") + (
                    "" if self.dev.has_tb else
                    "\n(older holotape: no turbo USB; update it)" if self.dev.has_d
                    else "\n(older holotape: no compressed stream; update it)"))
            self.dev_status.set(self.conn_text)
            self.go_btn.config(state="normal")
            self.stats_var.set(self.pad_stats("Ready."))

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
            self.port_error(self.port_var.get(), e)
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
        self.rec_btn.config(state="normal", text="Record log")

    def stop_stream(self):
        self.finish_record()
        self.rec_btn.config(state="disabled", text="Record log")
        if self.streamer:
            self.streamer.running = False
            self.streamer.join(timeout=8)
            self.streamer = None
        self.go_btn.config(text="Start streaming")

    # --- debug log ----------------------------------------------------------
    def toggle_record(self):
        if self.streamer and self.streamer.log is not None:
            self.finish_record()
            self.rec_btn.config(text="Record log")
        elif self.streamer:
            self.rec_settings = dict(self.settings)
            self.streamer.log = []
            self.rec_btn.config(text="Stop recording")

    def finish_record(self):
        """Saves the recording (CSV + summary), copies the summary to the
        clipboard and shows it."""
        st = self.streamer
        if not st or st.log is None:
            return
        rows, st.log = st.log, None
        if len(rows) < 3:
            messagebox.showinfo("PipStream", "Nothing was recorded (no frames "
                                "were sent while recording).")
            return
        folder = LOG_DIR
        os.makedirs(folder, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        # In turbo, t is when each frame finished writing (filled in by the
        # sender), so sort; columns differ by mode, so take them all.
        rows = sorted((dict(r) for r in rows), key=lambda r: r["t"])
        for r in rows:
            g = r.pop("grab_t", None)
            # screen grab started -> frame fully sent (turbo: t is when the
            # sender finished writing it)
            r["lag_ms"] = round((r["t"] - g) * 1000, 1) if g and r.get("write_ms", "") != "" else ""
        t0 = rows[0]["t"]
        ps = [x for x in getattr(self.dev, "ps_log", ())
              if t0 - 1 <= x[0] <= rows[-1]["t"]] if self.dev else []
        for r in rows:
            r["t"] = round(r["t"] - t0, 4)
        fields = list(rows[0])
        for r in rows:
            fields += [k for k in r if k not in fields]
        with open(os.path.join(folder, "pipstream-%s.csv" % stamp), "w",
                  newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, restval="")
            w.writeheader()
            w.writerows(rows)
        text = log_summary(rows, self.rec_settings, self.dev, ps)
        with open(os.path.join(folder, "pipstream-%s.txt" % stamp), "w") as fh:
            fh.write(text)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        messagebox.showinfo("PipStream", text + "\n\nCopied to the clipboard. "
                            "Saved with the per-frame CSV in:\n" + folder)

    def set_stats(self, st):
        self.stats = st

    def stream_error(self, msg):
        self.root.after(0, lambda: self.handle_stream_error(msg))

    def handle_stream_error(self, msg):
        self.stop_stream()
        self.stats_var.set(self.pad_stats("Stopped: error"))
        messagebox.showerror("PipStream", msg)

    # --- periodic GUI update ----------------------------------------------
    def check_port(self):
        """Shows how fast the USB port turned out to be next to the
        connection status, and warns once about a slow one."""
        speed = self.dev.link_speed() if self.dev and self.streamer else None
        if not speed:
            return
        level, line, advice = port_report(speed, self.port_info)
        text = self.conn_text + "\n" + line
        if self.dev_status.get() != text:
            self.dev_status.set(text)
        key = self.port_info["location"] or self.port_var.get()
        if level == "slow" and key not in self.warned_ports:
            self.warned_ports.add(key)
            # After this tick, so the preview keeps updating behind it.
            self.root.after(1, lambda: messagebox.showwarning(
                "PipStream: slow USB port", advice))

    def tick(self):
        self.check_port()
        st = self.stats
        if self.streamer and st:
            if "msg" in st:
                self.stats_var.set(self.pad_stats(st["msg"]))
            else:
                self.stats_var.set(self.pad_stats(
                    "%5.1f fps updated   %5.1f captured\n"
                    "%6.1f KB/s data    %6.1f KB/s on USB\n"
                    "%s %5.1f%%   last frame %5.1f KB\n"
                    "sent as %d %s%s\n"
                    "capture %4.0f ms  process %4.0f ms  send %4.0f ms%s" % (
                        st["fps"], st["cap_fps"], st["kbs"], st["wire"],
                        "changed" if st["comp"] else "rows sent", st["rows"],
                        st["frame_kb"], st["bands"],
                        "turbo message(s)" if st["turbo"] else
                        "packet(s)" if st["comp"] else "band(s)",
                        "  [full refresh]" if st["key"] else "",
                        st["cap_ms"], st["proc_ms"], st["send_ms"],
                        "\nfailed packets (frame resent): %d" % st["resends"]
                        if st["comp"] and not st["turbo"] else
                        "\n" + ("RGB565 full colour, VQ + escape" if st.get("vq")
                                 else "RGB565 full colour, compressed" if st.get("rq")
                                 else "RGB565 full colour")
                        if st["bpp"] == 16 else "")))
        if self.streamer and self.streamer.preview is not None:
            levels, (w, h, s, x, y) = self.streamer.preview
            if levels.ndim == 3:   # colour: already RGB
                im = Image.fromarray(levels)
            else:
                im = Image.frombytes("P", (w, h), levels.tobytes())
                im.putpalette(PREVIEW_PALETTE + [0] * (252 * 3))
                im = im.convert("RGB")
            self.preview_img = ImageTk.PhotoImage(im)
            self.canvas.itemconfig(self.canvas_img, image=self.preview_img)
        self.root.after(100, self.tick)

    STATS_LINES = 6

    def pad_stats(self, text):
        """Pads the stats text to a fixed number of lines (see the label)."""
        n = text.count("\n") + 1
        return text + "\n" * max(0, self.STATS_LINES - n)

    def refresh_sources(self):
        cur = self.src_var.get()
        self.sources = cap.list_sources()
        labels = [s.label for s in self.sources]
        self.src_box["values"] = labels
        self.src_var.set(cur if cur in labels else labels[0])
        self.sync()

    def on_close(self):
        self.disconnect()
        self.root.destroy()


def usb_port_info(port):
    """What the system says about where the Pip-Boy is plugged in:
    location ("6-1", or "1-4.2" behind a hub; None if unknown), hubs in
    between, and on Linux its USB bus and the buses of other controllers
    with nothing plugged in ([] elsewhere)."""
    info = {"location": None, "hubs": 0, "bus": None, "free": []}
    loc = next((p.location for p in serial.tools.list_ports.comports()
                if p.device == port), None)
    if not loc:
        return info
    loc = loc.split(":")[0]                 # drop the interface number
    info["location"], info["hubs"] = loc, loc.count(".")
    if sys.platform.startswith("linux"):
        try:
            info["bus"] = int(loc.split("-")[0])
            info["free"] = free_usb_buses(info["bus"])
        except (OSError, ValueError):
            pass
    return info


def free_usb_buses(bus, root="/sys/bus/usb/devices"):
    """Buses (the USB 2 side, which the Pip-Boy uses) of USB controllers
    other than `bus`'s that have nothing plugged in."""
    names = os.listdir(root)
    ctrl = lambda n: os.path.dirname(os.path.realpath(os.path.join(root, "usb%d" % n)))
    free = []
    for name in names:
        if not re.fullmatch(r"usb\d+", name):
            continue
        n = int(name[3:])
        with open(os.path.join(root, name, "speed")) as fh:
            usb2 = fh.read().strip() == "480"
        if (usb2 and ctrl(n) != ctrl(bus)
                and not any(x.startswith("%d-" % n) and ":" not in x for x in names)):
            free.append(n)
    return sorted(free)


def port_report(speed, info):
    """(level, status line, warning text) for a link_speed() result and
    usb_port_info(): level is 'good', 'fair' or 'slow'."""
    kbs, starved = speed
    where = " (bus %d)" % info["bus"] if info["bus"] else ""
    if kbs >= LINK_GOOD:
        return "good", "USB port%s: good, %.0f KB/s" % (where, kbs), ""
    if kbs >= LINK_SLOW:
        return "fair", ("USB port%s: OK, %.0f KB/s. Another port may be "
                        "faster." % (where, kbs)), ""
    if starved is None or starved < LINK_STARVED:
        # Slow, but not (or not known to be) for lack of data.
        return "fair", "USB: %.0f KB/s" % kbs, ""
    tips = []
    if info["hubs"]:
        tips.append("It is connected through a USB hub, dock or monitor (some "
                    "PC ports also have one built in). Try a port directly on "
                    "the computer.")
    if info["free"]:
        tips.append("It is on USB bus %d. This computer has other USB "
                    "controllers with nothing plugged in (bus %s). Try other "
                    "ports until the bus number shown under Device changes."
                    % (info["bus"], ", ".join(map(str, info["free"]))))
    tips.append("Try the other ports on the computer, both USB 2 and USB 3; "
                "they can belong to different USB controllers.")
    return "slow", "USB port%s: slow, %.0f KB/s" % (where, kbs), (
        "This USB port is slow for the Pip-Boy: %.0f KB/s, where %d or more is "
        "normal. The Pip-Boy spends most of its time waiting for data, so the "
        "frame rate will be low.\n\n%s\n\nStop streaming before you unplug it, "
        "then connect again. The speed is shown under Device while streaming."
        % (kbs, LINK_GOOD, "\n\n".join(tips)))


def port_access_hint(port):
    """(text, command) to add to an error when the user can't open the serial
    port on Linux or macOS: the group that owns it (dialout on Debian, Ubuntu
    and Fedora, uucp on Arch-based systems such as CachyOS) and how to join
    it. ('', '') when that is not the problem."""
    if IS_WIN or not port.startswith("/dev/"):
        return "", ""
    try:
        import grp
        import getpass
        if os.access(port, os.R_OK | os.W_OK):
            return "", ""
        g = grp.getgrgid(os.stat(port).st_gid)
        user = getpass.getuser()
    except (ImportError, OSError, KeyError):
        return "", ""
    if g.gr_name == "root":
        return ("\n\nYour user can't open %s, and only root can. Check the "
                "port, or your system's udev rules." % port), ""
    if user in g.gr_mem:
        # Added already (e.g. with usermod), but this login predates it.
        return ("\n\nYou're in the '%s' group, which can use %s, but this "
                "login session started before you were added. Log out and "
                "back in (or restart), then try again." % (g.gr_name, port)), ""
    cmd = "sudo usermod -aG %s $USER" % g.gr_name
    return ("\n\nYour user can't open %s: it belongs to the '%s' group. Add "
            "yourself to it with this command (copied to the clipboard), "
            "then log out and back in:\n\n    %s" % (port, g.gr_name, cmd)), cmd


def set_icon(root):
    """Window icon from pipstream.ico: Windows takes the .ico directly; Tk on
    macOS and Linux needs it as an image."""
    if not os.path.isfile(ICON):
        return
    try:
        if IS_WIN:
            root.iconbitmap(ICON)
        else:
            im = Image.open(ICON)
            im.size = max(im.info.get("sizes", [im.size]))
            root._icon = ImageTk.PhotoImage(im.convert("RGBA"))
            root.iconphoto(True, root._icon)
    except Exception:
        pass                            # a missing icon is not worth failing


def main():
    root = tk.Tk()
    set_icon(root)
    App(root)
    if cap.WARNING:
        root.after(300, lambda: messagebox.showwarning("PipStream", cap.WARNING))
    cap.keep_awake(True)
    try:
        root.mainloop()
    finally:
        cap.keep_awake(False)


if __name__ == "__main__":
    main()
