@echo off
title Render farm laptop
cd /d "%~dp0"
call find_python.bat
if not defined FARM_PYTHON exit /b 1
"%FARM_PYTHON%" -E -s run.py laptop %*
pause
