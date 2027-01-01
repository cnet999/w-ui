@echo off
cd /d "%~dp0"
python.exe server.py --preview %*
pause
