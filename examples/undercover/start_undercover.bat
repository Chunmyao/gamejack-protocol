@echo off
setlocal EnableExtensions
chcp 65001 >nul
title GameJack v1.0 - Undercover (Who is the Undercover)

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

set "UI_PORT=8776"
set "OPEN_UI=1"
set "IS_HELP=0"
set "HAS_THOUGHTS_FLAG=0"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--no-ui" set "OPEN_UI=0"
if /I "%~1"=="--help" set "IS_HELP=1"
if /I "%~1"=="-h" set "IS_HELP=1"
if /I "%~1"=="--expose-thoughts" set "HAS_THOUGHTS_FLAG=1"
if /I "%~1"=="--ui-port" (
    if not "%~2"=="" set "UI_PORT=%~2"
    shift
)
shift
goto parse_args
:args_done

if "%IS_HELP%"=="1" (
    "%PY%" "%SCRIPT_DIR%undercover.py" %*
    exit /b %ERRORLEVEL%
)

set "EXTRA_ARGS="
if "%HAS_THOUGHTS_FLAG%"=="0" (
    set "EXTRA_ARGS=--expose-thoughts public"
)

echo ================================================
echo   GameJack v1.0 - Undercover Launcher
echo   Python : %PY%
if "%OPEN_UI%"=="1" (
    echo   Web UI : http://127.0.0.1:%UI_PORT%/undercover.html
)
echo   Tip    : Pass --players 5 --undercover 1 --blank 1 for Blank mode
echo   Tip    : Pass --spectator-token YOUR_TOKEN for omniscient view
echo   Tip    : Pass --debug-token YOUR_TOKEN to enable /debug/state
echo   Tip    : Pass --port 8785 --ui-port 8786 if 8775/8776 is busy
echo   Stop   : Press Ctrl+C in this window
echo ================================================
echo.

if "%OPEN_UI%"=="1" (
    start "" /b cmd /c "timeout /t 2 /nobreak >nul && start "" http://127.0.0.1:%UI_PORT%/undercover.html"
)

"%PY%" "%SCRIPT_DIR%undercover.py" %EXTRA_ARGS% %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Server exited with code %EXIT_CODE%.
    echo If port 8775/8776 is already in use, stop the old process or run:
    echo   start_undercover.bat --port 8785 --ui-port 8786
    pause
)

exit /b %EXIT_CODE%
