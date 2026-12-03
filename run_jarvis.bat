@echo off
rem Launch the JARVIS desktop app without a console window.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" main.py %*
