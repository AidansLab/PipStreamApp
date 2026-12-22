"""
Checks unixcap.py's macOS code on a real Mac (GitHub Actions runner):
Quartz window list and positions, screen and window capture, keep-awake.

The runner has no Screen Recording permission, so captures show only the
desktop background and window titles may be empty; this checks that the
calls work and return sensible pictures, not what is in them.
"""

import os
import subprocess
import sys
import time

sys.path.insert(0, os.getcwd())
import unixcap as U  # noqa: E402

failed = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failed.append(what)


check(U.IS_MAC, "running on macOS")
check(U.Quartz is not None, "Quartz (pyobjc) imports")
print("HAS_DIRECT:", U.HAS_DIRECT)
print("WARNING:", (U.WARNING or "none").split("\n")[0])

srcs = U.list_sources()
print("sources:")
for s in srcs:
    print("   ", s.kind, "|", s.label)
check(srcs and srcs[0].kind == "desktop", "desktop source listed")
check(any(s.kind == "monitor" for s in srcs), "at least one display listed")

for s in srcs:
    if s.kind in ("desktop", "monitor"):
        t = time.perf_counter()
        img = U.capture(s, False)
        ms = (time.perf_counter() - t) * 1000
        check(img is not None and img.size[0] >= 100 and img.mode == "RGB",
              "capture %s -> %s in %.0f ms" % (s.label, getattr(img, "size", img), ms))

wins = [s for s in srcs if s.kind == "window"]
print("%d window(s) listed" % len(wins))
for s in wins[:3]:
    r = U._mac_rect(s.wid)
    img = U.capture(s, False)
    print("   %s: rect %s, capture %s" % (s.label[:40], r, getattr(img, "size", img)))
    if U.HAS_DIRECT:
        try:
            d = U._mac_direct(s.wid)
            print("      direct:", getattr(d, "size", d))
        except Exception as e:
            print("      direct failed:", type(e).__name__, e)

U.keep_awake(True)
ok = U._awake is not None and U._awake.poll() is None
check(ok, "caffeinate running for keep-awake")
if ok:
    out = subprocess.run(["pmset", "-g", "assertions"], capture_output=True,
                         text=True).stdout
    check("caffeinate" in out, "pmset shows caffeinate's assertion")
U.keep_awake(False)
check(U._awake is None, "keep-awake released")

if failed:
    sys.exit("%d check(s) failed" % len(failed))
print("all macOS checks passed")
