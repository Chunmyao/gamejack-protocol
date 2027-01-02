@echo off
cd /d "%~dp0"
..\..\.venv\Scripts\python.exe play_dualsense.py --mode headless --port 8765
pause
