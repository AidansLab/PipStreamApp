"""
macOS and Linux screen capture for PipStream (Windows: wincap.py). Lists
the desktop, displays and windows, grabs them, and keeps the computer
awake while the app is open.

pipstream.py imports this on macOS and Linux and wincap.py on Windows; both
provide the same names: list_sources, capture, recheck, UNCHANGED,
CAPTURE_PATH (read it as unixcap.CAPTURE_PATH, it changes), keep_awake,
HAS_DIRECT, HAS_FAST and WARNING.

  * Screens and screen areas: mss (macOS, and Linux under X11).
  * Window list and window position: Quartz on macOS (pyobjc), the X11
    window manager's _NET_CLIENT_LIST on Linux (python-xlib). Without that
    package only screens are listed.
  * Covered windows ("Capture window directly"): macOS only, through
    CGWindowListCreateImage where the system still provides it.

On Linux this is the X11 capture; Wayland sessions use waylandcap.py.
Forced under Wayland (PIPSTREAM_CAPTURE=x11) it only sees XWayland
programs; WARNING says so.
macOS needs the Screen Recording permission for the app that runs
PipStream (Terminal, or PipStream itself); without it, captures show only
the desktop background. WARNING says that too.
"""

import os
import shutil
import subprocess
import sys
import threading

from PIL import Image
import mss

IS_MAC = sys.platform == "darwin"

Quartz = None
Xlib = None
if IS_MAC:
    try:
        import Quartz
    except ImportError:
        pass
else:
    try:
        import Xlib.display
        import Xlib.error
        import Xlib.X
    except ImportError:
        Xlib = None

# "Capture window directly" needs CGWindowListCreateImage (macOS; Apple has
# deprecated it, so check it is there). "Fast capture" is Windows' Desktop
# Duplication: nothing to switch here.
HAS_DIRECT = Quartz is not None and hasattr(Quartz, "CGWindowListCreateImage")
HAS_FAST = False

# Returned by capture() when nothing changed. mss has no change detection,
# so this module never returns it; kept for the shared interface.
UNCHANGED = object()

BASE_PATH = "mss (Quartz)" if IS_MAC else "mss (X11)"
# How the last frame was captured (shown in the stats and debug log).
CAPTURE_PATH = BASE_PATH


def _warning():
    """A problem to show once at start-up, or None."""
    if IS_MAC:
        if Quartz is None:
            return ("Windows can't be listed: the pyobjc-framework-Quartz "
                    "package is missing (pip install -r requirements.txt). "
                    "Whole screens still work.")
        if (hasattr(Quartz, "CGPreflightScreenCaptureAccess")
                and not Quartz.CGPreflightScreenCaptureAccess()):
            # Adds this app to the list in System Settings (and may ask).
            if hasattr(Quartz, "CGRequestScreenCaptureAccess"):
                Quartz.CGRequestScreenCaptureAccess()
            return ("PipStream needs the Screen Recording permission, or it "
                    "only sees the desktop background.\n\nOpen System "
                    "Settings > Privacy & Security > Screen Recording, turn "
                    "it on for the app running PipStream (Terminal, or "
                    "PipStream itself), then restart PipStream.")
        return None
    if (os.environ.get("XDG_SESSION_TYPE") == "wayland"
            or os.environ.get("WAYLAND_DISPLAY")):
        return ("PIPSTREAM_CAPTURE=x11 is set in a Wayland session: X11 "
                "capture only sees XWayland programs, so other windows and "
                "the desktop will probably be black. Unset it to capture "
                "through the desktop's screen sharing instead.")
    if not os.environ.get("DISPLAY"):
        return "No X11 display found (DISPLAY is not set)."
    if Xlib is None:
        return ("Windows can't be listed: the python-xlib package is "
                "missing (pip install -r requirements.txt). Whole screens "
                "still work.")
    return None


WARNING = _warning()


class Source:
    def __init__(self, label, kind, rect=None, wid=None):
        self.label = label
        self.kind = kind    # 'desktop' | 'monitor' | 'window'
        self.rect = rect    # (l, t, r, b) for monitors
        self.wid = wid      # window number (macOS) or X11 window id


# mss and Xlib connections are not safe to share between threads (the GUI
# lists sources, the capture thread grabs): one of each per thread.
_local = threading.local()


def _sct():
    s = getattr(_local, "sct", None)
    if s is None:
        s = _local.sct = mss.mss()
    return s


def _xdisplay():
    d = getattr(_local, "xd", None)
    if d is None:
        d = _local.xd = Xlib.display.Display()
    return d


# --------------------------------------------------------------------------
# Windows: macOS
# --------------------------------------------------------------------------
def _mac_windows():
    opts = (Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements)
    out = []
    for w in Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or []:
        if w.get(Quartz.kCGWindowLayer, 0) != 0:
            continue            # menu bar, Dock, overlays
        b = w.get(Quartz.kCGWindowBounds) or {}
        if b.get("Width", 0) < 4 or b.get("Height", 0) < 4:
            continue
        owner = w.get(Quartz.kCGWindowOwnerName) or ""
        name = w.get(Quartz.kCGWindowName) or ""
        label = owner + (" - " + name if name and name != owner else "")
        if label:
            out.append(Source("Window: " + label[:70], "window",
                              wid=int(w[Quartz.kCGWindowNumber])))
    return out


def _mac_rect(wid):
    """(l, t, w, h) of the window in points, or None if it is gone or
    minimised. mss takes points too and returns real pixels."""
    info = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionIncludingWindow, wid)
    if not info:
        return None
    w = info[0]
    if not w.get(Quartz.kCGWindowIsOnscreen, False):
        return None
    b = w[Quartz.kCGWindowBounds]
    return int(b["X"]), int(b["Y"]), int(b["Width"]), int(b["Height"])


def _mac_direct(wid):
    """The window's own contents, even when covered, or None."""
    img = Quartz.CGWindowListCreateImage(
        Quartz.CGRectNull, Quartz.kCGWindowListOptionIncludingWindow, wid,
        Quartz.kCGWindowImageBoundsIgnoreFraming
        | Quartz.kCGWindowImageNominalResolution)
    if img is None:
        return None
    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    if w < 4 or h < 4:
        return None
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(img))
    # 32-bit little-endian, alpha first: bytes B, G, R, A.
    return Image.frombuffer("RGB", (w, h), bytes(data), "raw", "BGRX",
                            Quartz.CGImageGetBytesPerRow(img), 1).copy()


# --------------------------------------------------------------------------
# Windows: Linux (X11)
# --------------------------------------------------------------------------
def _x_name(d, w):
    p = w.get_full_property(d.intern_atom("_NET_WM_NAME"),
                            d.intern_atom("UTF8_STRING"))
    if p and p.value:
        v = p.value
        return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
    n = w.get_wm_name()
    if isinstance(n, bytes):
        n = n.decode("latin-1", "replace")
    return n or ""


def _x_windows():
    d = _xdisplay()
    root = d.screen().root
    prop = root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"),
                                  Xlib.X.AnyPropertyType)
    hidden = d.intern_atom("_NET_WM_STATE_HIDDEN")
    out = []
    for wid in (prop.value if prop else []):
        w = d.create_resource_object("window", wid)
        try:
            st = w.get_full_property(d.intern_atom("_NET_WM_STATE"),
                                     Xlib.X.AnyPropertyType)
            if st and hidden in st.value:
                continue        # minimised
            name = _x_name(d, w)
        except Xlib.error.XError:
            continue            # closed while listing
        if name:
            out.append(Source("Window: " + name[:70], "window", wid=int(wid)))
    return out


def _x_rect(wid):
    """(l, t, w, h) of the window's contents on the screen, or None if it
    is gone or not shown."""
    d = _xdisplay()
    w = d.create_resource_object("window", wid)
    try:
        if w.get_attributes().map_state != Xlib.X.IsViewable:
            return None
        g = w.get_geometry()
        pos = d.screen().root.translate_coords(w, 0, 0)
    except Xlib.error.XError:
        return None
    return pos.x, pos.y, g.width, g.height


# --------------------------------------------------------------------------
# Shared interface
# --------------------------------------------------------------------------
def list_sources():
    mons = _sct().monitors
    sources = [Source("Desktop (all screens)", "desktop")]
    for i, m in enumerate(mons[1:]):
        sources.append(Source(
            "Display %d (%dx%d)" % (i + 1, m["width"], m["height"]), "monitor",
            rect=(m["left"], m["top"], m["left"] + m["width"],
                  m["top"] + m["height"])))
    try:
        if Quartz is not None:
            sources += _mac_windows()
        elif Xlib is not None and os.environ.get("DISPLAY"):
            sources += _x_windows()
    except Exception:
        pass                    # screens still work without the window list
    return sources


def recheck():
    """Nothing to recalibrate (Windows checks its fast capture here)."""


def _grab(l, t, w, h):
    """RGB PIL image of a screen rectangle, clipped to the desktop."""
    d = _sct().monitors[0]
    r, b = min(l + w, d["left"] + d["width"]), min(t + h, d["top"] + d["height"])
    l, t = max(l, d["left"]), max(t, d["top"])
    if r - l < 4 or b - t < 4:
        return None             # off screen
    shot = _sct().grab({"left": l, "top": t, "width": r - l, "height": b - t})
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def capture(src, direct, fast=True, fit="Letterbox"):
    """Returns an RGB PIL image of the source, or None if it is gone.
    `fast` and `fit` are for Windows' fast capture and are ignored."""
    global CAPTURE_PATH
    if src.kind == "desktop":
        d = _sct().monitors[0]
        CAPTURE_PATH = BASE_PATH
        return _grab(d["left"], d["top"], d["width"], d["height"])
    if src.kind == "monitor":
        l, t, r, b = src.rect
        CAPTURE_PATH = BASE_PATH
        return _grab(l, t, r - l, b - t)
    if direct and HAS_DIRECT:
        try:
            img = _mac_direct(src.wid)
        except Exception:
            img = None
        if img is not None:
            CAPTURE_PATH = "Quartz (window direct)"
            return img
    try:
        if Quartz is not None:
            rect = _mac_rect(src.wid)
        elif Xlib is not None:
            rect = _x_rect(src.wid)
        else:
            rect = None
    except Exception:
        rect = None
    if rect is None or rect[2] < 4 or rect[3] < 4:
        return None
    CAPTURE_PATH = BASE_PATH
    return _grab(*rect)


# --------------------------------------------------------------------------
# Keep the computer awake
# --------------------------------------------------------------------------
# A helper process holds the request: caffeinate on macOS (-d display, -i
# idle sleep), systemd-inhibit on Linux. Both end by themselves when this
# process exits, even after a crash: caffeinate watches our pid (-w), and
# systemd-inhibit's child (tail --pid) exits with us, which releases the
# lock. Where neither tool exists this does nothing.
_awake = None


def keep_awake(on):
    global _awake
    if on and _awake is None:
        pid = str(os.getpid())
        if IS_MAC:
            cmd = ["caffeinate", "-d", "-i", "-w", pid]
        else:
            cmd = ["systemd-inhibit", "--what=idle:sleep", "--who=PipStream",
                   "--why=Streaming the screen to a Pip-Boy", "--mode=block",
                   "tail", "--pid=" + pid, "-f", "/dev/null"]
        if shutil.which(cmd[0]):
            try:
                _awake = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL)
            except OSError:
                _awake = None
    elif not on and _awake is not None:
        _awake.terminate()
        try:
            _awake.wait(2)
        except subprocess.TimeoutExpired:
            _awake.kill()
        _awake = None
