@echo off
rem Double click to open the MilliCap window.
cd /d "%~dp0"
start "" pythonw -m ui.app
