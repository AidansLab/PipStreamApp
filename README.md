# PipStreamApp

The computer side of **PipStream**: streams your screen, or a single window, to
a Pip-Boy 3000 over USB, in the Pip-Boy's four shades of green or in full
colour. It captures the picture, converts it and sends only what changed since
the last frame.

The Pip-Boy side is the PipStream holotape, installed from
[Pip-Boy.com](https://www.pip-boy.com/). Its source is in
[pip-boy-3000-holotapes](https://github.com/CodyTolene/pip-boy-3000-holotapes/tree/main/holotapes/PipStream).

## Download

Runs on **Windows**, **macOS** and **Linux** (X11 and Wayland sessions).

Get the file for your system from the
[Releases](https://github.com/AidansLab/PipStreamApp/releases) page. Python
doesn't need to be installed. Linux with Wayland also needs GStreamer, which
most desktops already have (see [Linux](#linux)).

| System               | File                            | To run it                        |
| -------------------- | ------------------------------- | -------------------------------- |
| Windows              | `PipStream.exe`                 | Open it                          |
| macOS, Apple Silicon | `PipStream-macos-arm64.zip`     | Unzip, then open `PipStream.app` |
| macOS, Intel         | `PipStream-macos-x86_64.zip`    | Unzip, then open `PipStream.app` |
| Linux, 64-bit PC     | `PipStream-linux-x86_64.tar.gz` | See [Linux](#linux)              |

The macOS version is experimental: it hasn't been tested much with a real
Pip-Boy yet.

### macOS

- The app isn't signed, so the first time, right-click it and choose **Open**. If
  macOS still blocks it, click **Open Anyway** in **System Settings > Privacy &
  Security**.
- PipStream needs the **Screen Recording** permission for the app that runs it
  (`PipStream.app`, or your terminal when running from source). macOS asks the
  first time; if not, turn it on in **System Settings > Privacy & Security >
  Screen Recording**, then restart PipStream. Without it, captures show only the
  desktop background.
- The Pip-Boy's port is named like `/dev/cu.usbmodem…`.

### Linux

- Extract the download and run it:

  ```sh
  tar -xzf PipStream-linux-x86_64.tar.gz
  ./PipStream
  ```

- **Wayland** (the default on most current desktops) uses the desktop's own
  screen sharing, as OBS and browsers do. The **Source** list offers **Screen**
  or **Window**; when streaming starts, the desktop asks which one to share
  (GNOME, KDE and Hyprland can share single windows; Sway only whole screens).
  Most desktops remember the choice, so it is only asked once. It needs
  GStreamer with its PipeWire plugin, which most desktops already have; the app
  says if it's missing:

  ```sh
  sudo apt install gstreamer1.0-tools gstreamer1.0-pipewire          # Debian/Ubuntu
  sudo dnf install gstreamer1-plugins-base-tools gstreamer1-plugin-pipewire  # Fedora
  sudo pacman -S gstreamer gst-plugin-pipewire                       # Arch
  ```

- **X11** sessions list screens and windows directly, like Windows.
- Your user needs access to serial ports: add it to the `dialout` group
  (`uucp` on Arch-based systems such as CachyOS, Manjaro and EndeavourOS), then
  log out and back in:

  ```sh
  sudo usermod -aG dialout $USER     # or: uucp
  ```

  If it can't open the port, PipStream says which group owns it and copies the
  right command to the clipboard.

- The Pip-Boy's port is named like `/dev/ttyACM0`.
- If the connection is unreliable just after plugging in, ModemManager may be
  probing the port. Tell it to leave STMicroelectronics devices alone with a
  udev rule, then replug:

  ```sh
  echo 'ATTRS{idVendor}=="0483", ENV{ID_MM_DEVICE_IGNORE}="1"' | sudo tee /etc/udev/rules.d/99-pipboy.rules
  sudo udevadm control --reload-rules
  ```

### Running from source

Install [Python 3](https://www.python.org/downloads/) and the packages in
`requirements.txt`, which picks the right ones for each system, then run
`pipstream.py` (use `python3` on macOS and Linux):

```sh
pip install -r requirements.txt
python pipstream.py
```

- **Windows**: `fastcap.py` (fast screen capture) sits next to `pipstream.py`;
  without it, or without the `dxcam` package, the app falls back to the slower
  GDI capture.
- **macOS**: Python from python.org includes Tk. With Homebrew's Python, also run
  `brew install python-tk`.
- **Linux**: install Tk if your distribution splits it out, e.g.
  `sudo apt install python3-tk` (Debian/Ubuntu) or
  `sudo dnf install python3-tkinter` (Fedora).

## Usage

1. Install the PipStream holotape on the Pip-Boy and connect it to the
   computer with a USB cable, ideally into a port on the back of the PC.
2. Close any Pip-Boy.com, Espruino Web IDE, or TWC upgrade page tabs connected to the Pip-Boy.
   Only one program can use the USB connection at a time.
3. Open PIPSTREAM on the Pip-Boy. It shows `WAITING FOR PC`.
4. Run PipStream (`PipStream.exe`, `PipStream.app`, or `python pipstream.py`).
5. Pick the Pip-Boy's port under **Device** and click **Connect**.
6. Pick a screen or window under **Source** and click **Start streaming**.

Pick the look under **Colours**: **Green (4 shades)** (default), **Full colour
(RGB565)**, or **Full colour, VQ + escape**, the fastest colour mode at around
30 frames per second for games and video.

## How it works

- **Capture** (`wincap.py` on Windows, `unixcap.py` on macOS and Linux X11,
  `waylandcap.py` on Linux Wayland):
  - **Windows**: Desktop Duplication grabs the screen from the GPU in about a
    millisecond, only when something changed, and works with Windows HDR on:
    frames are taken in 16-bit float, shrunk on the GPU and converted to normal
    (SDR) colours. A check against a normal screen grab at each start keeps the
    colours right; it falls back to GDI capture when needed.
  - **macOS and Linux (X11)**: [mss](https://github.com/BoboTB/python-mss)
    grabs the screen or a window's area; windows are listed through Quartz
    (macOS) or the X11 window manager (Linux).
  - **Linux (Wayland)** (`waylandcap.py`): the XDG desktop portal's screen
    sharing hands over a PipeWire stream, which a GStreamer helper turns into
    frames. Set `PIPSTREAM_CAPTURE=x11` to use X11 capture instead (it only
    sees XWayland programs).
  - **Capture window directly** (covered windows) is available on Windows and
    macOS (on Wayland, shared windows are always captured whole); **Fast
    capture** is Windows-only.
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
- PipStream measures the USB port while streaming (with Turbo USB) and shows the
  result under **Device**. 800 KB/s or more is normal; if the port is slow, it
  says so once and suggests what to try.
- Fast capture works with Windows HDR on; there's no need to turn HDR off.
- For video or camera footage in colour, try a **Colour tolerance** of about 16
  (Image tab): noticeably less data with little visible difference.
- **Record log** (next to Start streaming) saves a timing summary and a CSV in
  a `logs` folder and copies the summary to the clipboard, handy for bug
  reports.

While the app is open, the computer will not go to sleep or turn its screen
off. macOS does this with `caffeinate` and Linux with `systemd-inhibit` where
available; some Linux desktops may still blank the screen.

## Building

Build on the system you are building for, with PyInstaller:

```sh
pip install -r requirements.txt pyinstaller
build_exe.bat        # Windows: dist\PipStream.exe
./build.sh           # macOS: dist/PipStream.app, Linux: dist/PipStream
```

Each is a single app with Python and every package inside it. The macOS builds
are also made on GitHub at every push to the app's code (Actions tab, under
Artifacts).

To publish, attach `PipStream.exe`, the Linux binary packed as a `.tar.gz` (so it
stays executable) and the macOS zips to a GitHub release. GitHub wraps each macOS
artifact in a second zip: attach the inner one, without unpacking it.
