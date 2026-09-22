@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Collector is not installed in this folder.
    echo Run install_windows.bat first.
    echo.
    pause
    exit /b 1
)

if "%~1"=="" (
    start "Avito Collector" ".venv\Scripts\pythonw.exe" -m avito_collector.gui
    exit /b 0
)

".venv\Scripts\python.exe" -m avito_collector.cli %*
set RC=%ERRORLEVEL%
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Collector exited with code %RC%.
    echo Logs: output\gui.log and output\runs\RUN_ID\run.log
    echo.
    pause
)
exit /b %RC%
