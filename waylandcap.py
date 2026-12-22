"""
Wayland screen capture for PipStream, through the XDG desktop portal's
ScreenCast interface and PipeWire: the same route OBS and browsers use.
X11 sessions and macOS use unixcap.py, Windows wincap.py; all three provide
the same names: list_sources, capture, recheck, UNCHANGED, CAPTURE_PATH
(read it as waylandcap.CAPTURE_PATH, it changes), keep_awake, HAS_DIRECT,
HAS_FAST and WARNING.

Wayland does not let programs read the screen or other windows. Instead:
  1. The portal (org.freedesktop.portal.ScreenCast, on the session D-Bus,
     spoken through jeepney) shows the desktop's own picker, where the
     user chooses a screen or a window. PipStream cannot list windows.
  2. The portal hands back a PipeWire stream. A GStreamer helper process
     (gst-launch-1.0: pipewiresrc ! videoconvert ! videoscale) turns it
     into fixed-size BGRx frames on its stdout, which a reader thread
     keeps the newest of.
Where the portal supports it (version 4+), the choice is remembered (a
restore token in ~/.config/pipstream), so the picker is not shown again.
A session ends when capture stops being asked for (streaming stopped),
when the user stops sharing from the desktop, or when the app exits.

Needs: jeepney (bundled), and on the system gst-launch-1.0 with the
PipeWire plugin (Debian/Ubuntu: gstreamer1.0-tools gstreamer1.0-pipewire;
Fedora: gstreamer1-plugins-base-tools gstreamer1-plugin-pipewire). WARNING
says what is missing.
"""

import atexit
import itertools
import json
import os
import shutil
import subprocess
import threading
import time

from PIL import Image

from jeepney import DBusAddress, MatchRule, Properties, new_method_call
from jeepney.bus_messages import message_bus
from jeepney.io.blocking import Proxy, open_dbus_connection
from jeepney.wrappers import unwrap_msg

import unixcap

HAS_DIRECT = False      # portal windows are always captured "directly"
HAS_FAST = False
UNCHANGED = object()    # no new frame since the last capture()
CAPTURE_PATH = "Wayland portal"

PORTAL = DBusAddress("/org/freedesktop/portal/desktop",
                     bus_name="org.freedesktop.portal.Desktop",
                     interface="org.freedesktop.portal.ScreenCast")
MONITOR, WINDOW = 1, 2              # portal source types
CURSOR_EMBEDDED = 2
# Frames are scaled (keeping their shape, with black borders) to fit this
# box: plenty for a 480x320 screen, and it keeps the pipe from the helper
# to around 1.5 MB a frame.
BOX = (800, 600)
MAX_FPS = 30
IDLE_CLOSE = 3.0        # s without capture() before the session is closed
PICKER_TIMEOUT = 300    # s to wait for the user in the desktop's picker
CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME")
                          or os.path.expanduser("~/.config"), "pipstream")
TOKEN_FILE = os.path.join(CONFIG_DIR, "portal-tokens.json")


class PortalError(Exception):
    pass


class Cancelled(PortalError):
    pass


class Source:
    def __init__(self, label, types):
        self.label = label
        self.kind = "portal"
        self.types = types      # MONITOR or WINDOW
        self.failed = None      # why the last try failed; cleared by recheck


# --------------------------------------------------------------------------
# Portal
# --------------------------------------------------------------------------
def _var(v):
    """Value of a D-Bus variant as jeepney returns it: (signature, value)."""
    return v[1] if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str) else v


_info = None


def _portal_info():
    """{'version', 'types', 'cursors'} from the portal, or None if there is
    no ScreenCast portal. Cached."""
    global _info
    if _info is None:
        try:
            with open_dbus_connection(bus="SESSION") as conn:
                props = Properties(PORTAL)
                get = lambda n: _var(unwrap_msg(conn.send_and_get_reply(
                    props.get(n), timeout=5))[0])
                _info = {"version": get("version"),
                         "types": get("AvailableSourceTypes"),
                         "cursors": get("AvailableCursorModes")}
        except Exception as e:      # no bus, no portal, no ScreenCast
            _info = {"error": "%s: %s" % (type(e).__name__, e)}
    return None if "error" in _info else _info


def _load_tokens():
    try:
        with open(TOKEN_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save_token(types, token):
    t = _load_tokens()
    if token:
        t[str(types)] = token
    else:
        t.pop(str(types), None)
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(TOKEN_FILE, "w") as fh:
            json.dump(t, fh)
    except OSError:
        pass                        # the picker just shows again next time


class Session:
    """One portal ScreenCast session and its GStreamer helper."""

    _tokens = itertools.count(1)

    def __init__(self, src):
        self.src = src
        self.conn = open_dbus_connection(bus="SESSION", enable_fds=True)
        self.lock = threading.Lock()        # the connection is not thread-safe
        self.sender = self.conn.unique_name[1:].replace(".", "_")
        self.handle = None
        self.proc = None
        self.frame = None                   # newest frame (bytes)
        self.serial = 0                     # counts frames read
        self.served = -1                    # serial capture() last returned
        self.size = None
        self.used = time.time()             # last capture() call
        self.ended = None                   # why the stream stopped, if it did
        self.closing = False                # we are stopping it ourselves
        self.err = []                       # helper's stderr, last lines

    # --- D-Bus --------------------------------------------------------------
    def _request(self, method, signature, args, opts):
        """Calls a portal method that answers through a Request object, and
        waits for its Response signal. Returns the results dict."""
        tok = "pipstream%d_%d" % (os.getpid(), next(self._tokens))
        path = "/org/freedesktop/portal/desktop/request/%s/%s" % (self.sender, tok)
        rule = MatchRule(type="signal", interface="org.freedesktop.portal.Request",
                         member="Response", path=path)
        Proxy(message_bus, self.conn).AddMatch(rule)
        opts = dict(opts, handle_token=("s", tok))
        with self.conn.filter(rule) as q:
            unwrap_msg(self.conn.send_and_get_reply(
                new_method_call(PORTAL, method, signature, args + (opts,)),
                timeout=10))
            msg = self.conn.recv_until_filtered(q, timeout=PICKER_TIMEOUT)
        code, results = msg.body
        if code == 1:
            raise Cancelled("cancelled in the desktop's picker")
        if code != 0:
            raise PortalError("the portal refused (%s, code %d)" % (method, code))
        return {k: _var(v) for k, v in results.items()}

    def start(self, info):
        """Asks the portal for a stream (may show the desktop's picker) and
        starts the GStreamer helper on it."""
        r = self._request("CreateSession", "a{sv}", (), {
            "session_handle_token": ("s", "pipstream%d" % os.getpid())})
        self.handle = r["session_handle"]
        opts = {"types": ("u", self.src.types), "multiple": ("b", False)}
        if info["cursors"] & CURSOR_EMBEDDED:
            opts["cursor_mode"] = ("u", CURSOR_EMBEDDED)
        if info["version"] >= 4:
            opts["persist_mode"] = ("u", 2)         # until the user revokes it
            tok = _load_tokens().get(str(self.src.types))
            if tok:
                opts["restore_token"] = ("s", tok)
        self._request("SelectSources", "oa{sv}", (self.handle,), opts)
        r = self._request("Start", "osa{sv}", (self.handle, ""), {})
        if info["version"] >= 4:
            _save_token(self.src.types, r.get("restore_token"))
        streams = r.get("streams") or []
        if not streams:
            raise PortalError("the portal returned no stream")
        node, props = streams[0]
        props = {k: _var(v) for k, v in props.items()}
        with self.lock:
            reply = unwrap_msg(self.conn.send_and_get_reply(new_method_call(
                PORTAL, "OpenPipeWireRemote", "oa{sv}", (self.handle, {})),
                timeout=10))
        self.launch(reply[0].to_raw_fd(), node, props.get("size") or (1280, 720))

    def launch(self, fd, node, size):
        """Starts the GStreamer helper on PipeWire node `node` through the
        connection `fd` (closed here; the helper keeps its own copy).
        `size` is the source's (width, height)."""
        sw, sh = size
        s = min(BOX[0] / sw, BOX[1] / sh, 1.0)
        # Even sizes; the shape is kept (videoscale add-borders) if the
        # window is later resized.
        self.size = (max(16, int(sw * s) // 2 * 2), max(16, int(sh * s) // 2 * 2))
        w, h = self.size
        cmd = ["gst-launch-1.0", "-q",
               "pipewiresrc", "fd=%d" % fd, "path=%d" % node, "always-copy=true",
               "!", "videorate", "drop-only=true", "max-rate=%d" % MAX_FPS,
               "!", "videoconvert", "!", "videoscale", "add-borders=true",
               "!", "video/x-raw,format=BGRx,width=%d,height=%d" % (w, h),
               "!", "fdsink", "fd=1", "sync=false"]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE,
                                         pass_fds=(fd,), bufsize=0)
        finally:
            os.close(fd)                    # the helper has its own copy
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._stderr, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()

    # --- helper process -----------------------------------------------------
    def _read(self):
        n = self.size[0] * self.size[1] * 4
        out = self.proc.stdout
        while True:
            buf = bytearray(n)
            view, got = memoryview(buf), 0
            while got < n:
                k = out.readinto(view[got:])
                if not k:
                    # EOF: the stream stopped, unless close() stopped it.
                    if not self.closing:
                        self.ended = self.ended or "the stream ended"
                    return
                got += k
            self.frame = bytes(buf)
            self.serial += 1

    def _stderr(self):
        for line in self.proc.stderr:
            self.err = (self.err + [line.decode("utf-8", "replace").strip()])[-6:]

    def why(self):
        """The helper's error in a few words ("stream error: target not
        found"), or ''."""
        for line in reversed(self.err):
            if line.startswith("ERROR"):
                # "ERROR: from element /GstPipeline:...: stream error: x"
                return ": ".join(line.split(": ")[-2:])
        return self.err[-1] if self.err else ""

    def _watch(self):
        """Closes the session when capture() stops being called (streaming
        stopped) or the helper exits (sharing stopped from the desktop)."""
        while self.proc.poll() is None and time.time() - self.used < IDLE_CLOSE:
            time.sleep(0.5)
        if self.proc.poll() is not None and not self.closing:
            self.ended = self.ended or "the stream ended"
        self.close()

    def close(self):
        self.closing = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        with self.lock:
            if self.handle:
                try:
                    self.conn.send(new_method_call(DBusAddress(
                        self.handle, bus_name=PORTAL.bus_name,
                        interface="org.freedesktop.portal.Session"), "Close"))
                except Exception:
                    pass
                self.handle = None
            try:
                self.conn.close()
            except Exception:
                pass
        self.ended = self.ended or "closed"

    def image(self):
        """Newest frame as an RGB image, UNCHANGED, or None if none yet."""
        self.used = time.time()
        s = self.serial
        if s == self.served or self.frame is None:
            return UNCHANGED if self.frame is not None else None
        self.served = s
        return Image.frombuffer("RGB", self.size, self.frame, "raw", "BGRX", 0, 1)


# --------------------------------------------------------------------------
# Shared interface
# --------------------------------------------------------------------------
def _warning():
    if not shutil.which("gst-launch-1.0"):
        return ("Wayland screen capture needs GStreamer with its PipeWire "
                "plugin, which isn't installed. Install it, then restart "
                "PipStream:\n\nDebian/Ubuntu: sudo apt install "
                "gstreamer1.0-tools gstreamer1.0-pipewire\nFedora: sudo dnf "
                "install gstreamer1-plugins-base-tools gstreamer1-plugin-pipewire"
                "\nArch: sudo pacman -S gstreamer gst-plugin-pipewire")
    if shutil.which("gst-inspect-1.0"):
        try:
            r = subprocess.run(["gst-inspect-1.0", "pipewiresrc"],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
            if r.returncode != 0:
                return ("GStreamer is installed but its PipeWire plugin isn't. "
                        "Install it, then restart PipStream:\n\nDebian/Ubuntu: "
                        "sudo apt install gstreamer1.0-pipewire\nFedora: sudo "
                        "dnf install gstreamer1-plugin-pipewire\nArch: sudo "
                        "pacman -S gst-plugin-pipewire")
        except (OSError, subprocess.TimeoutExpired):
            pass
    if _portal_info() is None:
        return ("This Wayland desktop doesn't offer screen sharing through the "
                "XDG desktop portal (%s). Install your desktop's portal (e.g. "
                "xdg-desktop-portal-gnome, -kde or -wlr), or log in to an X11 "
                "session." % _info.get("error", "unknown"))
    return None


WARNING = _warning()


def list_sources():
    info = _portal_info()
    types = info["types"] if info else MONITOR
    out = []
    if types & MONITOR:
        out.append(Source("Screen (choose in the desktop's picker)", MONITOR))
    if types & WINDOW:
        out.append(Source("Window (choose in the desktop's picker)", WINDOW))
    return out


_session = None
_slock = threading.Lock()


def recheck():
    """Streaming is starting: let sources that failed (cancelled picker,
    sharing stopped) ask again."""
    global _info
    _info = None
    for s in list(_failed):
        s.failed = None
    _failed.clear()


_failed = set()


def capture(src, direct, fast=True, fit="Letterbox"):
    """Returns an RGB image of the source, UNCHANGED if no new frame came,
    or None (with CAPTURE_PATH saying why) if there is no stream."""
    global _session, CAPTURE_PATH
    if getattr(src, "kind", None) != "portal":
        return unixcap.capture(src, direct, fast, fit)
    if src.failed:
        CAPTURE_PATH = "Wayland portal: " + src.failed
        return None
    with _slock:
        s = _session
        if s is not None and (s.src is not src or s.ended):
            if s.ended and s.src is src and s.ended != "closed":
                why = s.ended + (" - " + s.why() if s.why() else "")
                src.failed = why + " (press Start streaming to choose again)"
                _failed.add(src)
            s.close()
            _session = s = None
            if src.failed:
                CAPTURE_PATH = "Wayland portal: " + src.failed
                return None
        if s is None:
            info = _portal_info()
            if info is None or WARNING:
                src.failed = "not available (see the warning at start-up)"
                _failed.add(src)
                CAPTURE_PATH = "Wayland portal: " + src.failed
                return None
            CAPTURE_PATH = "Wayland portal: waiting for the desktop's picker"
            s = Session(src)
            try:
                s.start(info)
            except Cancelled as e:
                s.close()
                src.failed = str(e) + " (press Start streaming to choose again)"
                _failed.add(src)
                CAPTURE_PATH = "Wayland portal: " + src.failed
                return None
            except Exception as e:
                s.close()
                src.failed = "%s: %s" % (type(e).__name__, e)
                _failed.add(src)
                CAPTURE_PATH = "Wayland portal: " + src.failed
                return None
            _session = s
    img = s.image()
    if img is None:
        # Started, no frame yet (or the helper failed at once).
        if s.err:
            CAPTURE_PATH = "Wayland portal: " + s.why()
        return UNCHANGED
    CAPTURE_PATH = "Wayland portal (PipeWire %dx%d)" % s.size
    return img


def _close_all():
    global _session
    with _slock:
        if _session is not None:
            _session.close()
            _session = None


atexit.register(_close_all)


def keep_awake(on):
    unixcap.keep_awake(on)
    if not on:
        _close_all()
