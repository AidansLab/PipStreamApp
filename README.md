# PipStreamApp

The computer side of **PipStream**: streams your screen, or a single window, to
a Pip-Boy 3000 over USB, in the Pip-Boy's four shades of green or in full
colour. It captures the picture, converts it and sends only what changed since
the last frame.

The Pip-Boy side is the PipStream holotape, installed from
[Pip-Boy.com](https://www.pip-boy.com/). Its source is in
[pip-boy-3000-holotapes](https://github.com/CodyTolene/pip-boy-3000-holotapes/tree/main/holotapes/PipStream).

## Download

Windows only. Download `PipStream.exe` from the
[Releases](https://github.com/AidansLab/PipStreamApp/releases) page and run it;
nothing else needs installing.

To run from source instead, install [Python 3](https://www.python.org/downloads/)
and the packages in `requirements.txt`, then run `python pipstream.py`:

```sh
pip install -r requirements.txt
```

`fastcap.py` (fast screen capture) sits next to `pipstream.py`; without it, or
without the `dxcam` package, the app falls back to the slower GDI capture.

## Usage

1. Install the PipStream holotape on the Pip-Boy and connect it to the
   computer with a USB cable, ideally into a port on the back of the PC.
2. Close any Pip-Boy.com, Espruino Web IDE, or TWC upgrade page tabs connected to the Pip-Boy.
   Only one program can use the USB connection at a time.
3. Open PIPSTREAM on the Pip-Boy. It shows `WAITING FOR PC`.
4. Run `PipStream.exe` (or `python pipstream.py`).
5. Pick the Pip-Boy's port under **Device** and click **Connect**.
6. Pick a screen or window under **Source** and click **Start streaming**.

Pick the look under **Colours**: **Green (4 shades)** (default), **Full colour
(RGB565)**, or **Full colour, VQ + escape**, the fastest colour mode at around
30 frames per second for games and video.

## How it works

- **Capture**: Windows Desktop Duplication grabs the screen from the GPU in
  about a millisecond, only when something changed, and works with Windows HDR
  on: frames are taken in 16-bit float, shrunk on the GPU and converted to
  normal (SDR) colours. A check against a normal screen grab at each start keeps
  the colours right; it falls back to GDI capture when needed.
- **Compression**: only what changed is sent. Green is run-length encoded; full
  colour is sent as small colour differences or as 2x2 blocks from a palette
  the app rebuilds every frame (vector quantisation), with blocks it can't match
  sent exactly. Capture and encoding run alongside sending, so the USB link is
  never idle.
- **Turbo USB**: native code on the Pip-Boy takes the USB data connection from
  Espruino in short sessions and receives the stream straight from the USB
  hardware (around 900 KB/s, against about 200 KB/s for Espruino packets),
  drawing it as it arrives. Its C source is in the holotape's
  [storage/PIPDEC.c](https://github.com/CodyTolene/pip-boy-3000-holotapes/blob/main/holotapes/PipStream/storage/PIPDEC.c).

Full colour needs PipStream 2.1 or later on the Pip-Boy; compressed and turbo
streaming need 2.0 or later, and older versions get the row-based method.

See the holotape's
[README](https://github.com/CodyTolene/pip-boy-3000-holotapes/blob/main/holotapes/PipStream/README.md)
for every setting and what to expect for speed.

## Tips

- **Use a USB port on the back of the PC.** Front-panel ports, monitor ports,
  docks and hubs can cut the speed by 10% or more.
- Fast capture works with Windows HDR on; there's no need to turn HDR off.
- For video or camera footage in colour, try a **Colour tolerance** of about 16
  (Image tab): noticeably less data with little visible difference.
- **Record log** (next to Start streaming) saves a timing summary and a CSV in
  a `logs` folder and copies the summary to the clipboard, handy for bug
  reports.

While the app is open, the computer will not go to sleep or turn its screen off.

## Building the exe

```sh
pip install -r requirements.txt pyinstaller
build_exe.bat
```

This writes `dist\PipStream.exe`, a single file with Python and every package
inside it. Attach it to a GitHub release to publish it.
