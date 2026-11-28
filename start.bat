@echo off
cd /d "%~dp0"
title Game Radio Sync
".venv\Scripts\python.exe" -m radiosync
pause
