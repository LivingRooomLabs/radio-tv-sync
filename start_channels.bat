@echo off
cd /d "%~dp0"
title Game Radio Sync - Channels
".venv\Scripts\python.exe" -m radiosync.channel
pause
