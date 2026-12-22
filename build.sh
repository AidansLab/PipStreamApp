#!/bin/sh
# Builds PipStream for macOS or Linux, to run without Python installed
# (Windows: build_exe.bat). Build on the system you are building for.
# Needs Python 3 with the packages in requirements.txt, plus PyInstaller:
#     pip install -r requirements.txt pyinstaller
#   macOS: dist/PipStream.app
#   Linux: dist/PipStream (a single file)
set -e
cd "$(dirname "$0")"
case "$(uname -s)" in
  Darwin)
    # --windowed makes an .app bundle; PyInstaller converts the .ico to the
    # .icns macOS needs (Pillow is installed for that).
    python3 -m PyInstaller --noconfirm --clean --windowed \
      --name PipStream --icon pipstream.ico --add-data "pipstream.ico:." \
      --osx-bundle-identifier com.aidanslab.pipstream \
      pipstream.py
    echo
    echo "Built dist/PipStream.app"
    ;;
  Linux)
    # python-xlib loads its extension modules at run time; bundle them all.
    python3 -m PyInstaller --noconfirm --clean --onefile --windowed \
      --name PipStream --add-data "pipstream.ico:." \
      --collect-submodules Xlib \
      pipstream.py
    echo
    echo "Built dist/PipStream"
    ;;
  *)
    echo "build.sh is for macOS and Linux; on Windows use build_exe.bat." >&2
    exit 1
    ;;
esac
