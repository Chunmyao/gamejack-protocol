@echo off
cd /d "%~dp0"
..\..\.venv\Scripts\python.exe demo_bot.py --uri ws://127.0.0.1:8765 --steps 50 --delay 0.25 --restart-on-over
pause
