@echo off
rem Only needed when other laptops cannot reach the manager. Lets your own networks in
rem on the farm's port, and removes a block that Windows adds after pressing Cancel.
net session >nul 2>&1
if errorlevel 1 (
  echo Windows will ask for permission to change the firewall.
  powershell -NoProfile -Command "Start-Process -Verb RunAs -FilePath '%~f0'"
  exit /b
)
cd /d "%~dp0"
call find_python.bat
if defined FARM_PYTHON netsh advfirewall firewall delete rule name=all dir=in program="%FARM_PYTHON%" >nul
netsh advfirewall firewall delete rule name="Laptop Render Farm" >nul
netsh advfirewall firewall add rule name="Laptop Render Farm" dir=in action=allow protocol=TCP localport=8470 remoteip=LocalSubnet,100.64.0.0/10 profile=any
netsh advfirewall firewall add rule name="Laptop Render Farm" dir=in action=allow protocol=UDP localport=8470 remoteip=LocalSubnet profile=any
echo.
echo Done. Close the manager and start it again, then try from the other laptop.
pause
