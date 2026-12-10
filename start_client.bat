@echo off
rem Opens the Proxy Chat client's window, which reads Stellaris's game.log on this PC and sends
rem the mod's events to the central server. The first run sets up Python packages in this folder.
cd /d "%~dp0"
if exist .venv\Scripts\pythonw.exe goto run

echo First run: setting up. This takes a minute.
py -3 -m venv .venv 2>nul || python -m venv .venv
if not exist .venv\Scripts\python.exe (
  echo.
  echo Python wasn't found. Install Python 3.11 or newer from python.org, then run this again.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -c "import tomllib, tkinter" 2>nul
if errorlevel 1 (
  echo.
  echo This PC's Python is too old. Install Python 3.11 or newer from python.org, then run this again.
  rmdir /s /q .venv
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m pip install --require-hashes -r requirements\relay.txt
if errorlevel 1 (
  echo.
  echo Setting up failed: see the message above. Run this again to retry.
  rmdir /s /q .venv
  pause
  exit /b 1
)

:run
start "" .venv\Scripts\pythonw.exe -m proxychat_relay gui
