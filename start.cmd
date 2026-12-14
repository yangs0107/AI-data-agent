@echo off
setlocal
powershell.exe -NoProfile -File "%~dp0start-conda.ps1" -OpenBrowser %*
if errorlevel 1 pause
