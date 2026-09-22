@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
set "LOG=%CD%\install.log"

> "%LOG%" echo [%DATE% %TIME%] Clean installation started

echo ===============================================================
echo  Avito Competitor Intelligence Collector v3.7.0
echo  CLEAN INSTALL
echo ===============================================================
echo.
echo This installer rebuilds the Python environment from scratch.
echo It deletes only program environment/build caches (.venv/build/dist),
echo NOT your data, output, browser_profile or config.toml.
echo.
echo Installation log: %LOG%
echo.

where py >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python Launcher "py" was not found.
    echo Install 64-bit Python 3.11 or newer from python.org.
    echo [ERROR] Python launcher not found.>> "%LOG%"
    pause
    exit /b 1
)

py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >> "%LOG%" 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.11 or newer is required.
    echo Install a current 64-bit Python 3 release from python.org and run this installer again.
    echo [ERROR] Python version is older than 3.11.>> "%LOG%"
    pause
    exit /b 1
)

echo [1/7] Removing old application environment...
if exist ".venv" (
    rmdir /S /Q ".venv" >> "%LOG%" 2>&1
    if exist ".venv" (
        echo [ERROR] Could not remove the old .venv.
        echo Close all Collector/Chromium windows from this folder and run installer again.
        echo [ERROR] Old .venv is locked and was not removed.>> "%LOG%"
        goto :fail
    )
)
if exist "build" rmdir /S /Q "build" >> "%LOG%" 2>&1
if exist "dist" rmdir /S /Q "dist" >> "%LOG%" 2>&1
for /D %%D in ("src\*.egg-info") do rmdir /S /Q "%%D" >> "%LOG%" 2>&1
for /D /R "src" %%D in (__pycache__) do @if exist "%%D" rmdir /S /Q "%%D" >> "%LOG%" 2>&1

echo [2/7] Creating a fresh virtual environment...
py -3 -m venv .venv >> "%LOG%" 2>&1
if errorlevel 1 goto :fail

echo [3/7] Updating installer tools...
".venv\Scripts\python.exe" -m pip install --upgrade pip setuptools wheel >> "%LOG%" 2>&1
if errorlevel 1 goto :fail

echo [4/7] Installing Collector as a clean package...
".venv\Scripts\python.exe" -m pip install --no-cache-dir --force-reinstall ".[dev]" >> "%LOG%" 2>&1
if errorlevel 1 goto :fail

echo [5/7] Installing Playwright Chromium...
".venv\Scripts\python.exe" -m playwright install chromium >> "%LOG%" 2>&1
if errorlevel 1 goto :fail

echo [6/7] Preparing configuration...
if not exist "config.toml" copy /Y "config.example.toml" "config.toml" >nul
if not exist "data" mkdir "data" >nul 2>&1
if not exist "output" mkdir "output" >nul 2>&1

echo [7/7] Verifying exactly which build Windows will run...
".venv\Scripts\python.exe" -m avito_collector.cli version > "%TEMP%\avito_collector_version.txt" 2>> "%LOG%"
if errorlevel 1 goto :fail
type "%TEMP%\avito_collector_version.txt"
type "%TEMP%\avito_collector_version.txt" >> "%LOG%"
findstr /C:"collector_version" "%TEMP%\avito_collector_version.txt" >nul
if errorlevel 1 goto :version_fail
findstr /C:"3.7.0" "%TEMP%\avito_collector_version.txt" >nul
if errorlevel 1 goto :version_fail
goto :version_ok

:version_fail
echo [ERROR] Installed runtime is not Collector 3.7.0.
echo [ERROR] Runtime version verification failed.>> "%LOG%"
goto :fail

:version_ok

".venv\Scripts\python.exe" -m avito_collector.cli db-check --config config.toml >> "%LOG%" 2>&1
if errorlevel 1 goto :fail

echo.
echo [OK] Clean installation completed successfully.
echo Double-click run_collector.bat to start the program.
echo.
echo Starting interface...
start "Avito Collector" ".venv\Scripts\pythonw.exe" -m avito_collector.gui
pause
exit /b 0

:fail
echo.
echo [ERROR] Installation failed.
echo Open this file and send it for diagnosis:
echo %LOG%
echo.
pause
exit /b 1
