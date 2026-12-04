@echo off
rem Builds dist\PipStream.exe: one file that runs without Python installed.
rem Needs Python 3 with the packages in requirements.txt, plus PyInstaller:
rem     pip install -r requirements.txt pyinstaller
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name PipStream --icon pipstream.ico --add-data "pipstream.ico;." ^
  pipstream.py || exit /b 1
echo.
echo Built dist\PipStream.exe
