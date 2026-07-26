@echo off
REM Launch the M500 GUI on Windows.
REM Usage:  run-gui.bat [--tray]      (--tray starts hidden in the system tray)
REM
REM One-time setup (from this folder):
REM     python -m venv %USERPROFILE%\m500venv
REM     %USERPROFILE%\m500venv\Scripts\pip install hid pystray pillow PyAudioWPatch
REM     :: hidapi.dll must also be on PATH — see WINDOWS.md
REM
REM No driver, no admin rights: Windows gives HID access to normal users, and the
REM keyboard hook needs no privileges either.

set VENV_PY=%USERPROFILE%\m500venv\Scripts\pythonw.exe
if not exist "%VENV_PY%" (
    echo error: venv python not found at %VENV_PY%
    echo create it with: python -m venv %%USERPROFILE%%\m500venv
    exit /b 1
)
start "" "%VENV_PY%" "%~dp0m500gui.py" %*
