@echo off
setlocal EnableExtensions
chcp 65001 >nul
title GameJack v1.0 - 2048

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..\..") do set "REPO_ROOT=%%~fI"

set "PY=%REPO_ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python not found. Create .venv or install Python 3.10+.
        pause
        exit /b 1
    )
    set "PY=python"
)

if defined PYTHONPATH (
    set "PYTHONPATH=%REPO_ROOT%\sdk\python\src;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%REPO_ROOT%\sdk\python\src"
)

set "UI_PORT=8766"
set "OPEN_UI=1"
set "IS_HELP=0"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--no-ui" set "OPEN_UI=0"
if /I "%~1"=="--help" set "IS_HELP=1"
if /I "%~1"=="-h" set "IS_HELP=1"
if /I "%~1"=="--ui-port" (
    if not "%~2"=="" set "UI_PORT=%~2"
    shift
)
shift
goto parse_args
:args_done

if "%IS_HELP%"=="1" (
    "%PY%" "%SCRIPT_DIR%game_2048.py" %*
    exit /b %ERRORLEVEL%
)

echo ================================================
echo   GameJack v1.0 - 2048 Launcher
echo   Python : %PY%
if "%OPEN_UI%"=="1" (
    echo   Web UI : http://127.0.0.1:%UI_PORT%/game_2048.html
)
echo   Tip    : Pass --debug-token YOUR_TOKEN to enable /debug/state
echo   Tip    : Pass --port 8775 --ui-port 8776 if 8765/8766 is busy
echo   Stop   : Press Ctrl+C in this window
echo ================================================
echo.

if "%OPEN_UI%"=="1" (
    start "" /b cmd /c "timeout /t 2 /nobreak >nul && start "" http://127.0.0.1:%UI_PORT%/game_2048.html"
)

"%PY%" "%SCRIPT_DIR%game_2048.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Server exited with code %EXIT_CODE%.
    echo If port 8765/8766 is already in use, stop the old process or run:
    echo   start_2048.bat --port 8775 --ui-port 8776
    pause
)

exit /b %EXIT_CODE%
