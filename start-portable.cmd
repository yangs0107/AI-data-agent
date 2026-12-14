@echo off
setlocal
"%~dp0offline\python\python.exe" -X utf8 "%~dp0start.py" --open-browser %*
if errorlevel 1 pause
