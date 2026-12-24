@echo off
rem Makes the laptop app start by itself when you sign in to Windows. Run it again to undo.
set "LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Laptop Render Farm.bat"
if exist "%LINK%" (
  del "%LINK%"
  echo The laptop app will no longer start by itself.
) else (
  >"%LINK%" echo @start "Render farm laptop" /min "%~dp0Start-Laptop.bat"
  echo The laptop app will now start by itself, minimised, when you sign in.
  echo Keep this folder where it is. Run this file again to undo.
)
pause
