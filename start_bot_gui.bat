@echo off
rem Opens the Proxy Chat bot window (no console). Pick a config there and press Start bot.
cd /d "%~dp0"
start "" .venv\Scripts\pythonw.exe -m proxychat_bot --gui
