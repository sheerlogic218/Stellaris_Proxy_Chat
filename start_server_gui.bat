@echo off
rem Opens the central server's window (no console): runs the server on this PC for clients on ZeroTier.
rem Stop the local bot first: the two use the same Discord bot and the same campaign file.
cd /d "%~dp0"
start "" .venv\Scripts\pythonw.exe -m proxychat_server --gui
