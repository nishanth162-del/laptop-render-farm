@echo off
title Render farm manager
cd /d "%~dp0"
call find_python.bat
if not defined FARM_PYTHON exit /b 1
"%FARM_PYTHON%" -E -s run.py manager %*
pause
