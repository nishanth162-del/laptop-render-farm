@echo off
rem Finds a Python to run the farm with. Blender brings its own, so nothing else is needed.
set "FARM_PYTHON="
if defined BLENDER_FOLDER for /d %%V in ("%BLENDER_FOLDER%\*") do if exist "%%V\python\bin\python.exe" set "FARM_PYTHON=%%V\python\bin\python.exe"
if defined FARM_PYTHON goto :eof
for /d %%B in ("%ProgramFiles%\Blender Foundation\*") do for /d %%V in ("%%B\*") do if exist "%%V\python\bin\python.exe" set "FARM_PYTHON=%%V\python\bin\python.exe"
if defined FARM_PYTHON goto :eof
for /d %%V in ("%ProgramFiles(x86)%\Steam\steamapps\common\Blender\*") do if exist "%%V\python\bin\python.exe" set "FARM_PYTHON=%%V\python\bin\python.exe"
if defined FARM_PYTHON goto :eof
echo.
echo  Blender was not found on this laptop.
echo.
echo  Install it from https://www.blender.org/download/ (not the Microsoft Store one),
echo  then start this again.
echo.
pause
