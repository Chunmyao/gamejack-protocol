@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0..\..\sdk\python\src;%PYTHONPATH%"
..\..\.venv\Scripts\python.exe ai_console.py --ws-uri ws://127.0.0.1:8765 --ui-port 8770 %*
if errorlevel 1 pause
