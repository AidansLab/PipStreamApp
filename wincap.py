"""
Windows screen capture for PipStream: lists the desktop, displays and
windows, and grabs them with Desktop Duplication (fastcap.py) or GDI.
Also keeps the PC awake while the app is open.

pipstream.py imports this on Windows and unixcap.py on macOS and Linux;
both provide the same names: list_sources, capture, recheck, UNCHANGED,
CAPTURE_PATH (read it as wincap.CAPTURE_PATH, it changes), keep_awake,
HAS_DIRECT, HAS_FAST and WARNING.
"""

import ctypes
import ctypes.wintypes as W
import threading
import time

import numpy as np
from PIL import Image, ImageGrab

# "Capture window directly" (Pillow's window capture) and "Fast capture"
# (Desktop Duplication) exist on Windows.
HAS_DIRECT = True
HAS_FAST = True
# A start-up problem to show once (unixcap.py uses it); none on Windows.
WARNING = None


# Real pixel coordinates on high-DPI displays (must run before Tk starts).
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except OSError:
    pass

# Optional: fast, HDR-safe screen capture through Desktop Duplication
# (fastcap.py, needs comtypes and dxcam). Without it, or where it can't be
# used, capture falls back to GDI.
try:
    import fastcap
except Exception:
    fastcap = None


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


gdi32 = ctypes.windll.gdi32
_HDC = ctypes.c_void_p
user32.GetDC.restype = _HDC
user32.GetDC.argtypes = [W.HWND]
user32.ReleaseDC.argtypes = [W.HWND, _HDC]
gdi32.CreateCompatibleDC.restype = _HDC
gdi32.CreateCompatibleDC.argtypes = [_HDC]
gdi32.CreateDIBSection.restype = ctypes.c_void_p
gdi32.CreateDIBSection.argtypes = [_HDC, ctypes.c_void_p, W.UINT,
                                   ctypes.POINTER(ctypes.c_void_p),
                                   W.HANDLE, W.DWORD]
gdi32.SelectObject.restype = ctypes.c_void_p
gdi32.SelectObject.argtypes = [_HDC, ctypes.c_void_p]
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
gdi32.DeleteDC.argtypes = [_HDC]
gdi32.BitBlt.argtypes = [_HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, _HDC, ctypes.c_int, ctypes.c_int,
                         W.DWORD]
SRCCOPY = 0x00CC0020


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("biSize", W.DWORD), ("biWidth", W.LONG), ("biHeight", W.LONG),
                ("biPlanes", W.WORD), ("biBitCount", W.WORD),
                ("biCompression", W.DWORD), ("biSizeImage", W.DWORD),
                ("biXPelsPerMeter", W.LONG), ("biYPelsPerMeter", W.LONG),
                ("biClrUsed", W.DWORD), ("biClrImportant", W.DWORD),
                ("colors", W.DWORD * 3)]


class ScreenGrabber:
    """Copies a screen rectangle with GDI through ctypes. Pillow's
    ImageGrab does the same in C but keeps Python's GIL for the whole copy
    (~25 ms, and it always copies every screen), which stalls the turbo
    sender thread; ctypes lets the GIL go during each call. Keeps its
    bitmap between frames; one per thread."""

    def __init__(self):
        self.size = None
        self.mdc = self.bmp = self.old = None
        self.bits = ctypes.c_void_p()

    def _alloc(self, w, h):
        self.free()
        bi = _BitmapInfo()
        bi.biSize = ctypes.sizeof(_BitmapInfo) - ctypes.sizeof(W.DWORD * 3)
        bi.biWidth, bi.biHeight = w, -h          # top-down rows
        bi.biPlanes, bi.biBitCount = 1, 32
        self.mdc = gdi32.CreateCompatibleDC(None)
        self.bmp = gdi32.CreateDIBSection(self.mdc, ctypes.byref(bi), 0,
                                          ctypes.byref(self.bits), None, 0)
        if not self.mdc or not self.bmp:
            self.free()
            raise OSError("could not create a %dx%d capture bitmap" % (w, h))
        self.old = gdi32.SelectObject(self.mdc, self.bmp)
        self.size = (w, h)

    def free(self):
        if self.mdc:
            if self.old:
                gdi32.SelectObject(self.mdc, self.old)
            gdi32.DeleteDC(self.mdc)
        if self.bmp:
            gdi32.DeleteObject(self.bmp)
        self.mdc = self.bmp = self.old = None
        self.size = None

    def grab(self, l, t, w, h):
        """RGB PIL image of the screen rectangle at (l, t), w x h, in
        virtual-screen pixels."""
        if self.size != (w, h):
            self._alloc(w, h)
        sdc = user32.GetDC(None)
        try:
            gdi32.BitBlt(self.mdc, 0, 0, w, h, sdc, l, t, SRCCOPY)
        finally:
            user32.ReleaseDC(None, sdc)
        gdi32.GdiFlush()
        buf = (ctypes.c_ubyte * (w * h * 4)).from_address(self.bits.value)
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()


_grabbers = threading.local()

# Returned by capture() when Desktop Duplication reports nothing new on
# screen: there is no new frame to process or send.
UNCHANGED = object()


class DxgiGrabber:
    """Desktop Duplication through fastcap: the GPU's copy of the screen in
    16-bit float (right on HDR and SDR displays), shrunk on the GPU, and
    only when the screen changed. Each monitor is checked once per stream
    against a GDI grab of it, which also measures how bright Windows shows
    SDR content; if they don't agree it uses GDI. Any failure (a fullscreen
    mode switch, a UAC prompt, fastcap missing) falls back to GDI for 2 s.
    One for the whole app."""

    def __init__(self):
        self.cap = None
        self.ok = {}            # Output -> True/False once checked
        self.served = {}        # Output -> (image serial, level, region)
        self.retry_at = 0.0
        self.lock = threading.Lock()

    def recheck(self):
        """Check and calibrate again (each time streaming starts: HDR or the
        SDR brightness slider may have changed)."""
        with self.lock:
            self.ok.clear()
            self.served.clear()
            if self.cap:
                for o in self.cap.outputs:
                    o.scale = None

    def _check(self, o, k, gdi):
        """Calibrates o against a GDI grab of the whole monitor; returns
        True/False, or None to try again (too little to compare, e.g. a
        black screen)."""
        ol, ot, orr, ob = o.rect
        f = o.level(k)
        g = gdi.grab(ol, ot, orr - ol, ob - ot)
        sc = fastcap.HdrCapture.calibrate(f, g, k)
        if sc is None:
            return None
        img = fastcap.HdrCapture.to_srgb8(f, sc).astype(np.int16)
        ref = np.asarray(g.resize((img.shape[1], img.shape[0]),
                                  Image.Resampling.BOX)).astype(np.int16)
        if float(np.median(np.abs(img - ref))) > 4:
            return False
        o.scale = sc
        return True

    def grab(self, l, t, w, h, gdi, k):
        """RGB PIL image of the region shrunk 2^k times, UNCHANGED, or None
        to use GDI. `gdi` is a ScreenGrabber, for the check."""
        global CAPTURE_PATH
        if fastcap is None:
            CAPTURE_PATH = "GDI (fast capture not installed)"
            return None
        if time.time() < self.retry_at:
            CAPTURE_PATH = "GDI (Desktop Duplication unavailable)"
            return None
        with self.lock:
            try:
                if self.cap is None:
                    self.cap = fastcap.HdrCapture()
                o = self.cap.find(l, t, w, h)
                if o is None:
                    CAPTURE_PATH = "GDI (area spans screens)"
                    return None
                if self.ok.get(o) is False:
                    CAPTURE_PATH = "GDI (Desktop Duplication check failed)"
                    return None
                o.update()
                if o.mip is None:
                    return UNCHANGED            # no desktop image yet
                if o.scale is None:
                    r = self._check(o, k, gdi)
                    if r is None:
                        return None             # GDI for now, check again
                    self.ok[o] = r
                    if not r:
                        CAPTURE_PATH = "GDI (Desktop Duplication check failed)"
                        return None
                CAPTURE_PATH = ("Desktop Duplication (float, SDR x%.2f)"
                                % (1.0 / o.scale))
                key = (o.serial, k, (l, t, w, h))
                if self.served.get(o) == key:
                    return UNCHANGED
                self.served[o] = key
                rgb = fastcap.HdrCapture.to_srgb8(
                    fastcap.HdrCapture.crop(o, l, t, w, h, k), o.scale)
            except Exception:
                self.cap = None
                self.ok.clear()
                self.served.clear()
                self.retry_at = time.time() + 2.0
                CAPTURE_PATH = "GDI (Desktop Duplication unavailable)"
                return None
        return Image.fromarray(rgb)


_dxgi = DxgiGrabber()
# How the last frame was captured (shown in the stats and debug log).
CAPTURE_PATH = "GDI"


def _fast_level(w, h, fit, out_w=480, out_h=320):
    """Mip level for fast capture: how many times the GPU can halve a w x h
    area and still keep at least the pixels the fitted picture needs."""
    s = (min if fit == "Letterbox" else max)(out_w / w, out_h / h)
    k = 0
    while k < 3 and s * (2 << k) <= 1.0:
        k += 1
    return k


def capture(src, direct, fast=True, fit="Letterbox"):
    """Returns an RGB PIL image of the source, None if it is gone, or
    UNCHANGED if nothing on screen changed (fast capture only). Fast capture
    may return it already shrunk (still the same shape)."""
    global CAPTURE_PATH
    g = getattr(_grabbers, "g", None)
    if g is None:
        g = _grabbers.g = ScreenGrabber()
    if fast and not direct:
        if src.kind == "desktop":
            rect = (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
                    user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))
        elif src.kind == "monitor":
            l, t, r, b = src.rect
            rect = (l, t, r - l, b - t)
        elif user32.IsWindow(src.hwnd):
            l, t, r, b = window_rect(src.hwnd)
            rect = (l, t, r - l, b - t) if r - l >= 4 and b - t >= 4 else None
        else:
            rect = None
        if rect:
            img = _dxgi.grab(*rect, gdi=g, k=_fast_level(rect[2], rect[3], fit))
            if img is not None:
                return img
    else:
        CAPTURE_PATH = "GDI (window direct)" if direct else "GDI"
    if src.kind == "desktop":
        l, t = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        return g.grab(l, t, user32.GetSystemMetrics(78),
                      user32.GetSystemMetrics(79))
    if src.kind == "monitor":
        l, t, r, b = src.rect
        return g.grab(l, t, r - l, b - t)
    if not user32.IsWindow(src.hwnd):
        return None
    if direct:
        # Window contents even when covered: Pillow (keeps the GIL while it
        # copies, so turbo can stall a little more in this mode).
        return ImageGrab.grab(window=src.hwnd)
    l, t, r, b = window_rect(src.hwnd)
    if r - l < 4 or b - t < 4:
        return None
    return g.grab(l, t, r - l, b - t)



def recheck():
    """Check and calibrate fast capture again (each time streaming starts)."""
    _dxgi.recheck()



# Keep the PC awake while the app is open: no sleep and no screen-off (the
# screen is what gets streamed). Windows ends this request by itself when
# the process exits, even after a crash; it is also cleared on a normal exit.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def keep_awake(on):
    ctypes.windll.kernel32.SetThreadExecutionState(
        ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0))
