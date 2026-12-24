@echo off
title Render farm laptop
cd /d "%~dp0"
call find_python.bat
if not defined FARM_PYTHON exit /b 1
set FARM_LOOP=1
:start
"%FARM_PYTHON%" -E -s run.py laptop %*
rem 42 means that the app updated itself and wants to start again.
if %errorlevel%==42 goto start
pause
