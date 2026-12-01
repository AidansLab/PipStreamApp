# PipStreamApp

The computer side of **PipStream**: streams your screen, or a single window, to
a Pip-Boy 3000 over USB. It captures the picture, dithers it to the Pip-Boy's
four shades of green and sends only the rows that changed since the last frame.

The Pip-Boy side is the PipStream holotape, installed from
[Pip-Boy.com](https://www.pip-boy.com/). Its source is in
[pip-boy-3000-holotapes](https://github.com/CodyTolene/pip-boy-3000-holotapes/tree/main/holotapes/PipStream).

## Requirements

- Windows
- [Python 3](https://www.python.org/downloads/)
- The packages in `requirements.txt`:

  ```sh
  pip install -r requirements.txt
  ```

## Usage

1. Install the PipStream holotape on the Pip-Boy and connect it to the
   computer with a USB cable.
2. Close any Pip-Boy.com, Espruino Web IDE, or TWC upgrade page tabs connected to the Pip-Boy.
   Only one program can use the USB connection at a time.
3. Open PIPSTREAM on the Pip-Boy. It shows `WAITING FOR PC`.
4. Run `python pipstream.py`.
5. Pick the Pip-Boy's port under **Device** and click **Connect**.
6. Pick a screen or window under **Source** and click **Start streaming**.

See the holotape's
[README](https://github.com/CodyTolene/pip-boy-3000-holotapes/blob/main/holotapes/PipStream/README.md)
for every setting and what to expect for speed.
