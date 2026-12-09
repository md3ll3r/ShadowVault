@echo off
cd /d "%~dp0"
python -m shadowvault gui
if errorlevel 1 pause
