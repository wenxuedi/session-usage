@echo off
rem Runs install.ps1 without changing the PowerShell settings of this computer.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set result=%errorlevel%
pause
exit /b %result%
