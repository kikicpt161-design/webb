@echo off
cd /d "%~dp0"
"%LOCALAPPDATA%\Python\pythoncore-3.14-64\python.exe" admin_web.py --set-password
pause
